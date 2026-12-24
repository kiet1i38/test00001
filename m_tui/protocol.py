"""Backend that drives the native ``m-tui-protocol`` binary over stdio.

The binary is a long-lived subprocess speaking newline-delimited JSON RPC:
each request is one JSON object on stdin, each response one JSON object on
stdout, strictly one response per request. Requests are serialized through a
lock, so at most one request is in flight at any time.

Requests::

    {"op": "start"}
    {"op": "conversations"}
    {"op": "messages", "id": "<thread id>"}
    {"op": "send", "id": "<thread id>", "text": "<message>"}
    {"op": "reply", "id": "<thread id>", "message_id": "<id>", "text": "<message>"}
    {"op": "react", "id": "<thread id>", "message_id": "<id>", "text": "<emoji or empty>"}
    {"op": "unsend", "id": "<thread id>", "message_id": "<id>"}
    {"op": "attach", "id": "<thread id>", "path": "<abs path>", "image": <bool>}
    {"op": "download", "id": "<thread id>", "attachment_id": "<id>", "path": "<abs path>"}
    {"op": "history", "id": "<thread id>"}
    {"op": "restore", "pin": "<6-digit PIN>"}   (pin optional; omit to resume pending)

Responses::

    {"error": "optional message"}                      (any op)
    {"conversations": [{"id", "title", "preview", "encrypted"?}, ...]}
    {"messages": [{"sender", "text", "attachment_id"?, "id"?, "from_me"?,
                   "reply_to"?, "reactions"?, "unsent"?,
                   "attachment_kind"?, "attachment_size"?}, ...]}
    {"history": {"status": "loaded|end|pin_required|restore_pending|unavailable",
                 "added": N, "reason": "..."?}}
    {"restore": {"status": "done|already_done|wrong_pin|locked|invalid_pin|unavailable",
                 "attempts_remaining": N?, "reason": "..."?}}

Safety rules implemented here:

* stderr of the child is discarded, never surfaced (it may hold secrets).
* A timeout, EOF, cancellation mid-RPC, oversize response, or malformed
  response poisons the connection: a late or garbled response would
  desynchronize the stream, so the backend refuses further requests instead
  of risking mixed-up replies.
* Requests are never retried automatically — a timed-out ``send`` may
  already have been delivered, and retrying could duplicate the message.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path
from typing import Any

from .models import (
    BackendClosedError,
    BackendError,
    BackendUnavailableError,
    Conversation,
    HistoryResult,
    Message,
    Reaction,
    ReplyTo,
    RestoreResult,
)

BINARY_NAME = "m-tui-protocol"
DEFAULT_TIMEOUT = 90.0
DEFAULT_CLOSE_TIMEOUT = 5.0
HISTORY_TIMEOUT = 90.0  # history/restore can take up to 75 s on the helper side
_MAX_ERROR_LEN = 200
# Stream buffer limit and max acceptable response size.  The default 64 KiB
# asyncio limit is too small for media metadata; we allow up to 32 MiB per
# response line (16 MiB file base64-encoded plus JSON overhead) and poison
# the connection if a line exceeds that.
STREAM_LIMIT = 40 * 1024 * 1024
MAX_RESPONSE_BYTES = 32 * 1024 * 1024


class ProtocolError(BackendError):
    """The native backend misbehaved (timeout, desync, EOF, error response)."""

    def __init__(self, message: str, *, unconfirmed: bool = False) -> None:
        super().__init__(message)
        self.unconfirmed = unconfirmed


def _default_binary_path() -> str:
    """Locate the binary: <project root>/bin first, then PATH."""
    project_root = Path(__file__).resolve().parent.parent
    candidate = project_root / "bin" / BINARY_NAME
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    on_path = shutil.which(BINARY_NAME)
    if on_path is not None:
        return on_path
    raise BackendUnavailableError(
        f"cannot find the {BINARY_NAME!r} binary: expected an executable at "
        f"{candidate} or on PATH. Build or install it, or run 'm-tui --demo' "
        "for the offline demo."
    )


def _short(text: str) -> str:
    text = text.replace("\n", " ").strip()
    return text if len(text) <= _MAX_ERROR_LEN else text[: _MAX_ERROR_LEN] + "…"


class ProtocolBackend:
    """Backend talking to the native binary over newline-delimited JSON RPC."""

    def __init__(
        self,
        binary_path: str | None = None,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        close_timeout: float = DEFAULT_CLOSE_TIMEOUT,
    ) -> None:
        self._binary_path = binary_path
        self._timeout = timeout
        self._close_timeout = close_timeout
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._broken = False

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        if self._proc is not None:
            if self._broken:
                raise BackendClosedError(
                    "protocol backend is broken; create a new ProtocolBackend "
                    "to reconnect"
                )
            return
        path = self._binary_path or _default_binary_path()
        try:
            self._proc = await asyncio.create_subprocess_exec(
                path,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=STREAM_LIMIT,
            )
        except OSError as exc:
            self._proc = None
            raise BackendUnavailableError(
                f"failed to launch {BINARY_NAME!r} at {path}: "
                f"{exc.strerror or exc}. Check that it is executable, or run "
                "'m-tui --demo' for the offline demo."
            ) from exc
        try:
            await self._request({"op": "start"})
        except BackendError as exc:
            await self.close()
            raise BackendUnavailableError(
                f"the {BINARY_NAME!r} binary at {path} did not start cleanly: "
                f"{exc} Rebuild or reinstall it, or run 'm-tui --demo'."
            ) from exc

    async def close(self) -> None:
        proc = self._proc
        self._proc = None
        self._broken = True
        if proc is None:
            return
        if proc.stdin is not None:
            try:
                proc.stdin.close()  # EOF on stdin tells the binary to exit
            except (BrokenPipeError, ConnectionResetError, RuntimeError):
                pass
        try:
            await asyncio.wait_for(proc.wait(), self._close_timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()

    # -- public operations -------------------------------------------------

    async def conversations(self) -> list[Conversation]:
        response = await self._request({"op": "conversations"})
        items = response.get("conversations")
        if not isinstance(items, list):
            return self._desync("'conversations' response missing its list")
        return [self._parse_conversation(item) for item in items]

    async def messages(self, thread_id: str) -> list[Message]:
        response = await self._request({"op": "messages", "id": thread_id})
        items = response.get("messages")
        if not isinstance(items, list):
            return self._desync("'messages' response missing its list")
        return [self._parse_message(item) for item in items]

    async def send(self, thread_id: str, text: str) -> None:
        try:
            await self._request({"op": "send", "id": thread_id, "text": text})
        except ProtocolError as exc:
            raise ProtocolError(
                f"{exc} The message may already have been delivered — "
                "check the conversation before retrying."
            ) from exc

    async def reply(self, thread_id: str, message_id: str, text: str) -> None:
        await self._message_action(
            {"op": "reply", "id": thread_id, "message_id": message_id, "text": text}
        )

    async def react(self, thread_id: str, message_id: str, emoji: str) -> None:
        await self._message_action(
            {"op": "react", "id": thread_id, "message_id": message_id, "text": emoji}
        )

    async def unsend(self, thread_id: str, message_id: str) -> None:
        await self._message_action(
            {"op": "unsend", "id": thread_id, "message_id": message_id}
        )

    async def _message_action(self, payload: dict[str, Any]) -> None:
        try:
            await self._request(payload)
        except ProtocolError as exc:
            if exc.unconfirmed and "delivery is unconfirmed" not in str(exc).casefold():
                raise ProtocolError(
                    f"{exc} Delivery is unconfirmed; check the conversation "
                    "before retrying. No automatic retry was attempted.",
                    unconfirmed=True,
                ) from exc
            raise
        except BackendClosedError as exc:
            if self._broken and self._proc is not None:
                raise ProtocolError(
                    f"{exc} Delivery is unconfirmed; check the conversation "
                    "before retrying. No automatic retry was attempted.",
                    unconfirmed=True,
                ) from exc
            raise

    async def send_attachment(self, thread_id: str, path: str, *, image: bool) -> None:
        abs_path = os.path.abspath(os.path.expanduser(path))
        try:
            await self._request(
                {"op": "attach", "id": thread_id, "path": abs_path, "image": image}
            )
        except ProtocolError as exc:
            raise ProtocolError(
                f"{exc} The attachment may already have been delivered — "
                "check the conversation before retrying."
            ) from exc

    async def download(self, thread_id: str, attachment_id: str, path: str) -> None:
        abs_path = os.path.abspath(os.path.expanduser(path))
        await self._request(
            {
                "op": "download",
                "id": thread_id,
                "attachment_id": attachment_id,
                "path": abs_path,
            }
        )

    async def load_history(self, thread_id: str) -> HistoryResult:
        response = await self._request({"op": "history", "id": thread_id})
        raw = response.get("history")
        if not isinstance(raw, dict):
            return self._desync("'history' response missing its object")
        status = raw.get("status", "")
        if not isinstance(status, str) or status not in {
            "loaded", "end", "pin_required", "restore_pending", "unavailable",
        }:
            return self._desync(f"'history' response has invalid status {status!r}")
        added = raw.get("added", 0)
        if type(added) is not int or added < 0:
            return self._desync("'history' response 'added' must be a non-negative int")
        reason = raw.get("reason", "")
        if not isinstance(reason, str):
            return self._desync("'history' response 'reason' must be a string")
        return HistoryResult(status=status, added=added, reason=reason)

    async def restore_history(self, pin: str | None = None) -> RestoreResult:
        payload: dict[str, Any] = {"op": "restore"}
        if pin is not None:
            payload["pin"] = pin
        try:
            response = await self._request(payload)
        finally:
            # Drop the PIN reference as soon as the call is made.
            payload.pop("pin", None)
            pin = None
        raw = response.get("restore")
        if not isinstance(raw, dict):
            return self._desync("'restore' response missing its object")
        status = raw.get("status", "")
        if not isinstance(status, str) or status not in {
            "done", "already_done", "wrong_pin", "locked", "invalid_pin", "unavailable",
        }:
            return self._desync(f"'restore' response has invalid status {status!r}")
        attempts = raw.get("attempts_remaining")
        if attempts is not None and (type(attempts) is not int or attempts < 0):
            return self._desync(
                "'restore' response 'attempts_remaining' must be a non-negative int"
            )
        reason = raw.get("reason", "")
        if not isinstance(reason, str):
            return self._desync("'restore' response 'reason' must be a string")
        return RestoreResult(
            status=status, attempts_remaining=attempts, reason=reason,
        )

    # -- request/response machinery ----------------------------------------

    def _timeout_for_op(self, op: str) -> float:
        """Return the timeout for one operation.

        history and restore can take up to 75 s on the helper side, so they
        get a longer timeout than the default.
        """
        if op in {"history", "restore"}:
            return max(self._timeout, HISTORY_TIMEOUT)
        return self._timeout

    async def _request(self, payload: dict[str, Any]) -> dict[str, Any]:
        op = payload.get("op", "")
        timeout = self._timeout_for_op(str(op))
        async with self._lock:
            proc = self._proc
            if proc is None or self._broken:
                raise BackendClosedError("protocol backend is not running")
            if proc.returncode is not None:
                self._broken = True
                raise BackendClosedError(
                    f"protocol backend exited unexpectedly (code {proc.returncode})"
                )
            assert proc.stdin is not None and proc.stdout is not None
            try:
                proc.stdin.write(json.dumps(payload).encode() + b"\n")
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError) as exc:
                self._broken = True
                raise BackendClosedError(
                    "protocol backend closed its input unexpectedly"
                ) from exc
            try:
                raw = await asyncio.wait_for(proc.stdout.readline(), timeout)
            except asyncio.TimeoutError as exc:
                # A late response would desync every later read, so the
                # connection is poisoned rather than reused.
                self._broken = True
                raise ProtocolError(
                    f"timed out after {timeout:g}s waiting for the "
                    f"'{payload['op']}' response",
                    unconfirmed=payload.get("op") in {"reply", "react", "unsend"},
                ) from exc
            except asyncio.CancelledError:
                # The caller was cancelled mid-RPC; a response may still
                # arrive later and desync the stream, so poison.
                self._broken = True
                raise
            except ValueError as exc:
                # readline() raised because the line exceeded the stream
                # buffer limit; the stream is desynchronised.
                self._broken = True
                raise ProtocolError(
                    f"oversize response to '{payload['op']}': line exceeded "
                    f"the {STREAM_LIMIT}-byte stream buffer",
                    unconfirmed=payload.get("op") in {"reply", "react", "unsend"},
                ) from exc
            if raw == b"":
                self._broken = True
                raise BackendClosedError(
                    "protocol backend closed the connection (EOF)"
                )
            if len(raw) > MAX_RESPONSE_BYTES:
                self._broken = True
                raise ProtocolError(
                    f"oversize response to '{payload['op']}': {len(raw)} bytes "
                    f"exceeds the {MAX_RESPONSE_BYTES}-byte limit",
                    unconfirmed=payload.get("op") in {"reply", "react", "unsend"},
                )
            try:
                response = json.loads(raw)
            except json.JSONDecodeError as exc:
                self._broken = True
                raise ProtocolError(
                    "protocol desync: response was not valid JSON",
                    unconfirmed=payload.get("op") in {"reply", "react", "unsend"},
                ) from exc
            if not isinstance(response, dict):
                self._broken = True
                raise ProtocolError(
                    "protocol desync: response was not a JSON object",
                    unconfirmed=payload.get("op") in {"reply", "react", "unsend"},
                )
            error = response.get("error")
            if error:
                # A well-formed error response keeps the stream in sync.
                raise ProtocolError(
                    f"backend error during '{payload['op']}': {_short(str(error))}"
                )
            return response

    def _desync(self, detail: str) -> Any:
        self._broken = True
        raise ProtocolError(f"protocol desync: {detail}")

    def _parse_conversation(self, item: Any) -> Conversation:
        if not isinstance(item, dict):
            return self._desync("conversation entry was not an object")
        try:
            conv_id, title, preview = item["id"], item["title"], item["preview"]
        except KeyError as exc:
            return self._desync(f"conversation entry missing key {exc}")
        if not all(isinstance(v, str) for v in (conv_id, title, preview)):
            return self._desync("conversation fields must be strings")
        encrypted = item.get("encrypted", False)
        if not isinstance(encrypted, bool):
            return self._desync("conversation 'encrypted' field must be a bool")
        return Conversation(
            id=conv_id, title=title, preview=preview, encrypted=encrypted
        )

    def _parse_message(self, item: Any) -> Message:
        if not isinstance(item, dict):
            return self._desync("message entry was not an object")
        try:
            sender, text = item["sender"], item["text"]
        except KeyError as exc:
            return self._desync(f"message entry missing key {exc}")
        if not isinstance(sender, str) or not isinstance(text, str):
            return self._desync("message fields must be strings")
        attachment_id = item.get("attachment_id", "")
        message_id = item.get("id", "")
        if not isinstance(attachment_id, str) or not isinstance(message_id, str):
            return self._desync("message 'attachment_id' and 'id' fields must be strings")
        from_me = item.get("from_me", False)
        unsent = item.get("unsent", False)
        if not isinstance(from_me, bool) or not isinstance(unsent, bool):
            return self._desync("message 'from_me' and 'unsent' fields must be bools")
        attachment_kind = item.get("attachment_kind", "")
        if not isinstance(attachment_kind, str):
            return self._desync("message 'attachment_kind' field must be a string")
        if attachment_kind and attachment_kind not in {"image", "video", "audio", "file"}:
            return self._desync(
                "message 'attachment_kind' field must be one of "
                "'image', 'video', 'audio', 'file' or empty"
            )
        attachment_size = item.get("attachment_size", 0)
        if type(attachment_size) is not int or attachment_size < 0:
            return self._desync(
                "message 'attachment_size' field must be a non-negative int"
            )
        timestamp_ms = item.get("timestamp_ms", 0)
        if type(timestamp_ms) is not int or timestamp_ms < 0:
            return self._desync(
                "message 'timestamp_ms' field must be a non-negative int"
            )

        reply_to: ReplyTo | None = None
        if "reply_to" in item:
            raw_reply = item["reply_to"]
            if not isinstance(raw_reply, dict):
                return self._desync("message 'reply_to' field must be an object")
            try:
                reply_sender, reply_text = raw_reply["sender"], raw_reply["text"]
            except KeyError as exc:
                return self._desync(f"message reply_to entry missing key {exc}")
            if not isinstance(reply_sender, str) or not isinstance(reply_text, str):
                return self._desync("message reply_to fields must be strings")
            if len(reply_text) > 120:
                return self._desync("message reply_to preview exceeds 120 characters")
            reply_to = ReplyTo(sender=reply_sender, text=reply_text)

        reactions: list[Reaction] = []
        if "reactions" in item:
            raw_reactions = item["reactions"]
            if not isinstance(raw_reactions, list):
                return self._desync("message 'reactions' field must be a list")
            for raw_reaction in raw_reactions:
                if not isinstance(raw_reaction, dict):
                    return self._desync("message reaction entry was not an object")
                try:
                    emoji = raw_reaction["emoji"]
                    count = raw_reaction["count"]
                    mine = raw_reaction["mine"]
                except KeyError as exc:
                    return self._desync(f"message reaction entry missing key {exc}")
                if not isinstance(emoji, str) or type(count) is not int or count < 0:
                    return self._desync("message reaction emoji/count fields are invalid")
                if not isinstance(mine, bool):
                    return self._desync("message reaction 'mine' field must be a bool")
                reactions.append(Reaction(emoji=emoji, count=count, mine=mine))

        return Message(
            sender=sender,
            text=text,
            attachment_id=attachment_id,
            id=message_id,
            from_me=from_me,
            reply_to=reply_to,
            reactions=reactions,
            unsent=unsent,
            attachment_kind=attachment_kind,
            attachment_size=attachment_size,
            timestamp_ms=timestamp_ms,
        )
