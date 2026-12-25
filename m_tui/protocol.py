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
    {"op": "open_view_once", "id": "<thread id>", "message_id": "<id>"}
    {"op": "attach", "id": "<thread id>", "path": "<abs path>", "image": <bool>,
     "view_once": "once"|"replay"?}   (view_once omitted for ordinary sends)
    {"op": "download", "id": "<thread id>", "attachment_id": "<id>", "path": "<abs path>"}
    {"op": "history", "id": "<thread id>"}
    {"op": "restore", "pin": "<6-digit PIN>"}   (pin optional; omit to resume pending)

Responses::

    {"error": "optional message", "code": "auth"?}       (any op)
    {"conversations": [{"id", "title", "preview", "encrypted"?}, ...]}
    {"messages": [{"sender", "text", "attachment_id"?, "id"?, "from_me"?,
                   "reply_to"? ({"sender", "text", "id"?}), "reactions"?,
                   "unsent"?, "attachment_kind"?, "attachment_size"?,
                   "attachment_width"?, "attachment_height"?,
                   "view_once"? ("available" | "opened")}, ...]}
    {"image": "<base64>", "mime": "image/png|image/jpeg|image/webp",
     "replays_left": N}                                (open_view_once)

``attachment_width`` and ``attachment_height`` are pixel dimensions. They are
omitted when unknown; when present, both are integers in the range 1..20000.
The native transports do not specify whether EXIF orientation has been applied,
so consumers must not assume that the pair is rotated for display.

``view_once`` is present only for a received view-once photo whose picture the
helper can still hand over: ``available`` while it can be opened, ``opened``
once it was. Any other value is treated as absent.

An ``open_view_once`` response is at most ``MAX_RESPONSE_BYTES``: the helper
sends the "opened" notice to the sender before it returns the picture, so a
failure here may already have counted as an opening and is never retried
automatically. The base64 text is decoded strictly and dropped immediately; the
bytes never appear in an error message, ``repr`` or log line.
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
* Operation requests are never retried automatically — a timed-out ``send``
  may already have been delivered, and retrying could duplicate the message.
* Failed starts are reaped. Auth failures wait for a cookie-file fingerprint
  change; network/timeout failures use bounded backoff before a fresh start.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from collections.abc import Callable
from dataclasses import dataclass
import json
import os
import shutil
import signal
import time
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
    ViewOnceImage,
)
from .setup import cookie_path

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
# How many unread notices the backend keeps. The helper sends few, and old ones
# would only describe moments long past.
MAX_NOTICES = 4
# The helper caps an open_view_once response at MAX_RESPONSE_BYTES, so the
# stream reader must accept a line that long (plus its newline) instead of
# poisoning the connection with a picture that was already opened.
assert STREAM_LIMIT > MAX_RESPONSE_BYTES
VIEW_ONCE_MIMES = frozenset(
    {"image/png", "image/jpeg", "image/webp", "video/mp4", "video/webm"}
)
VIEW_ONCE_STATES = frozenset({"available", "opened"})
_START_RETRY_DELAYS = (5.0, 15.0, 30.0, 60.0)
_START_CLOSE_TIMEOUT = 0.5


@dataclass(frozen=True, slots=True)
class _StartFailure:
    message: str
    auth: bool
    cookie_fingerprint: tuple[int, int, int] | None = None


class ProtocolError(BackendError):
    """The native backend misbehaved (timeout, desync, EOF, error response)."""

    def __init__(
        self,
        message: str,
        *,
        unconfirmed: bool = False,
        code: str | None = None,
        backend_message: str | None = None,
        response_error: bool = False,
        timed_out: bool = False,
    ) -> None:
        super().__init__(message)
        self.unconfirmed = unconfirmed
        self.code = code if isinstance(code, str) and code else None
        self.backend_message = backend_message
        self.response_error = response_error
        self.timed_out = timed_out


def _default_binary_path() -> str:
    """Locate the binary: <project root>/bin first, then PATH."""
    project_root = Path(__file__).resolve().parent.parent
    candidate = project_root / "bin" / (BINARY_NAME + ".exe" if os.name == "nt" else BINARY_NAME)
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


def _attachment_dimensions(item: dict[str, Any]) -> tuple[int, int]:
    """Return a validated pair, treating every malformed value as unknown."""
    width = item.get("attachment_width", 0)
    height = item.get("attachment_height", 0)
    if type(width) is not int or type(height) is not int:
        return 0, 0
    if not (1 <= width <= 20000 and 1 <= height <= 20000):
        return 0, 0
    return width, height


class ProtocolBackend:
    """Backend talking to the native binary over newline-delimited JSON RPC."""

    def __init__(
        self,
        binary_path: str | None = None,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        close_timeout: float = DEFAULT_CLOSE_TIMEOUT,
        cookie_file: str | os.PathLike[str] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._binary_path = binary_path
        self._timeout = timeout
        self._close_timeout = close_timeout
        self._cookie_file = Path(cookie_file) if cookie_file is not None else None
        self._clock = clock
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._start_lock = asyncio.Lock()
        self._close_lock = asyncio.Lock()
        self._broken = False
        self._closed = False
        self._start_in_flight = False
        self._start_done: asyncio.Event | None = None
        self._started_once = False
        self._start_failure: _StartFailure | None = None
        self._network_failure_count = 0
        self._last_network_failure_at: float | None = None
        self._conversations_version: int = 0
        self._conversations_cache: list[Conversation] | None = None
        self._messages_cache: dict[str, tuple[int, list[Message]]] = {}
        self._notices: list[str] = []

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        async with self._start_lock:
            if self._closed:
                raise BackendClosedError("protocol backend is closed")
            if self._proc is not None:
                if self._broken:
                    raise BackendClosedError(
                        "protocol backend is broken; create a new ProtocolBackend "
                        "to reconnect"
                    )
                return
            if self._broken and self._started_once and self._start_failure is None:
                raise BackendClosedError(
                    "protocol backend is broken; create a new ProtocolBackend "
                    "to reconnect"
                )

            failure = self._start_failure
            if failure is not None:
                if failure.auth:
                    if self._cookie_fingerprint() == failure.cookie_fingerprint:
                        raise BackendUnavailableError(failure.message)
                    # A new login in another terminal makes one fresh attempt.
                    self._clear_start_failure()
                elif not self._start_retry_allowed():
                    raise BackendUnavailableError(failure.message)

            self._broken = False
            self._start_in_flight = True
            start_done = asyncio.Event()
            self._start_done = start_done
            try:
                try:
                    path = self._binary_path or _default_binary_path()
                except BackendUnavailableError:
                    self._clear_start_failure()
                    raise
                try:
                    # Do not publish the process until creation finishes. close()
                    # may run during this await and cannot reap an unknown process.
                    proc = await asyncio.create_subprocess_exec(
                        path,
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.DEVNULL,
                        limit=STREAM_LIMIT,
                        start_new_session=os.name != "nt",
                    )
                except OSError as exc:
                    if self._closed:
                        raise BackendClosedError("protocol backend is closed") from exc
                    self._proc = None
                    self._broken = False
                    self._clear_start_failure()
                    raise BackendUnavailableError(
                        f"failed to launch {BINARY_NAME!r} at {path}: "
                        f"{exc.strerror or exc}. Check that it is executable, or run "
                        "'m-tui --demo' for the offline demo."
                    ) from exc
                except asyncio.CancelledError:
                    await self._reap_failed_start()
                    self._broken = False
                    self._clear_start_failure()
                    if self._closed:
                        raise BackendClosedError("protocol backend is closed") from None
                    raise

                if os.name == "nt":
                    import pywintypes

                    try:
                        self._watch_windows_child(proc)
                    except pywintypes.error:
                        # Some hosts already constrain children to their job.
                        # The native helper itself needs no subprocesses.
                        pass
                if self._closed:
                    await self._reap_process(proc, self._reap_timeout())
                    raise BackendClosedError("protocol backend is closed")
                # There is no await between this check and publication, so close()
                # either happened above or will see and reap the published process.
                self._proc = proc

                try:
                    await self._request({"op": "start"})
                except asyncio.CancelledError:
                    await self._reap_failed_start()
                    self._broken = False
                    self._clear_start_failure()
                    if self._closed:
                        raise BackendClosedError("protocol backend is closed") from None
                    raise
                except BackendError as exc:
                    await self._reap_failed_start()
                    if self._closed:
                        raise BackendClosedError("protocol backend is closed") from exc
                    if self._is_auth_start_error(exc):
                        message = self._safe_start_message(exc, path, auth=True)
                        self._start_failure = _StartFailure(
                            message, True, self._cookie_fingerprint()
                        )
                        self._network_failure_count = 0
                        self._last_network_failure_at = None
                        self._broken = False
                        raise BackendUnavailableError(message) from exc
                    if self._is_retryable_start_error(exc):
                        message = self._safe_start_message(exc, path, auth=False)
                        self._network_failure_count += 1
                        self._last_network_failure_at = self._now()
                        self._start_failure = _StartFailure(message, False)
                        self._broken = False
                        raise BackendUnavailableError(message) from exc

                    # Missing helpers, crashes, and malformed protocol responses
                    # retain the installation-oriented diagnostic.
                    self._clear_start_failure()
                    self._broken = False
                    raise BackendUnavailableError(
                        self._fatal_start_message(path, exc)
                    ) from exc
                else:
                    if self._closed:
                        raise BackendClosedError("protocol backend is closed")
                    self._started_once = True
                    self._broken = False
                    self._clear_start_failure()
            finally:
                self._start_in_flight = False
                start_done.set()

    async def close(self) -> None:
        # Never take _start_lock here: quitting must interrupt a connecting start.
        async with self._close_lock:
            was_closed = self._closed
            self._closed = True
            self._broken = True
            self._clear_start_failure()
            start_done = (
                self._start_done
                if self._start_in_flight and not was_closed
                else None
            )
            timeout = self._reap_timeout()
            deadline = asyncio.get_running_loop().time() + timeout
            proc = self._proc
            if proc is not None:
                await self._reap_process(proc, timeout)
            if start_done is not None and not start_done.is_set():
                # Let the interrupted request publish BackendClosedError to its
                # caller, but never wait beyond the in-flight close deadline.
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining > 0:
                    try:
                        await asyncio.wait_for(start_done.wait(), remaining)
                    except asyncio.TimeoutError:
                        pass
            if self._proc is proc:
                self._proc = None

    def _now(self) -> float:
        return self._clock() if self._clock is not None else time.monotonic()

    def _clear_start_failure(self) -> None:
        self._start_failure = None
        self._network_failure_count = 0
        self._last_network_failure_at = None

    def _start_retry_allowed(self) -> bool:
        if self._last_network_failure_at is None:
            return True
        index = min(max(self._network_failure_count - 1, 0), len(_START_RETRY_DELAYS) - 1)
        delay = _START_RETRY_DELAYS[index]
        return self._now() - self._last_network_failure_at >= delay

    def _cookie_fingerprint(self) -> tuple[int, int, int] | None:
        try:
            path = self._cookie_file or Path(cookie_path())
            stat = path.stat()
        except (OSError, RuntimeError, ValueError):
            return None
        return stat.st_mtime_ns, stat.st_ino, stat.st_size

    @staticmethod
    def _is_auth_start_error(exc: BackendError) -> bool:
        return isinstance(exc, ProtocolError) and exc.code == "auth"

    @staticmethod
    def _is_retryable_start_error(exc: BackendError) -> bool:
        return isinstance(exc, ProtocolError) and (exc.response_error or exc.timed_out)

    @staticmethod
    def _safe_start_message(exc: BackendError, path: str, *, auth: bool) -> str:
        if isinstance(exc, ProtocolError) and exc.backend_message is not None:
            message = exc.backend_message
        else:
            message = str(exc)
        message = _short(message)
        folded = message.casefold()
        forbidden = (str(path), "did not start cleanly", "Rebuild or reinstall")
        if any(term and term.casefold() in folded for term in forbidden):
            if auth:
                return "Facebook sign-in failed. Run 'm-tui login' to sign in again."
            return "Messenger start failed; check the network and retry"
        if message:
            return message
        if auth:
            return "Facebook sign-in failed. Run 'm-tui login' to sign in again."
        return "Messenger start failed; check the network and retry"

    @staticmethod
    def _fatal_start_message(path: str, exc: BackendError) -> str:
        return (
            f"the {BINARY_NAME!r} binary at {path} did not start cleanly: "
            f"{exc} Rebuild or reinstall it, or run 'm-tui --demo'."
        )

    def _reap_timeout(self) -> float:
        if self._start_in_flight:
            return min(self._close_timeout, _START_CLOSE_TIMEOUT)
        return self._close_timeout

    async def _reap_failed_start(self) -> None:
        proc = self._proc
        self._broken = True
        if proc is not None:
            # Keep the process published until reaping finishes so a concurrent
            # close() can join the same wait/kill instead of missing it.
            await self._reap_process(proc, self._reap_timeout())
        if self._proc is proc:
            self._proc = None

    @staticmethod
    def _watch_windows_child(proc: asyncio.subprocess.Process) -> None:
        # Keep the job handle with the process so even a hung helper's
        # descendants cannot keep stdout open after cancellation.
        import win32api
        import win32con
        import win32job

        job = win32job.CreateJobObject(None, "")
        level = win32job.JobObjectExtendedLimitInformation
        limits = win32job.QueryInformationJobObject(job, level)
        limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, level, limits)
        access = win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE
        child = win32api.OpenProcess(access, False, proc.pid)
        win32job.AssignProcessToJobObject(job, child)
        proc._windows_job = job

    @staticmethod
    def _kill_process(proc: asyncio.subprocess.Process) -> None:
        # Helpers start in a new session, so this also kills children holding
        # stdout/stderr open after the direct child has exited.
        try:
            if os.name == "nt":
                job = getattr(proc, "_windows_job", None)
                if job is not None:
                    proc._windows_job = None
                    job.Close()
                elif proc.returncode is None:
                    proc.kill()
            else:
                os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    async def _reap_process(
        self, proc: asyncio.subprocess.Process, timeout: float | None = None
    ) -> None:
        if timeout is None:
            timeout = self._close_timeout
        if proc.stdin is not None:
            try:
                proc.stdin.close()  # EOF on stdin tells the binary to exit
            except (BrokenPipeError, ConnectionResetError, RuntimeError):
                pass
        try:
            await asyncio.wait_for(proc.wait(), timeout)
        except asyncio.TimeoutError:
            self._kill_process(proc)
            await proc.wait()
        except asyncio.CancelledError:
            self._kill_process(proc)
            await proc.wait()
            raise
        finally:
            if os.name == "nt" and getattr(proc, "_windows_job", None) is not None:
                self._kill_process(proc)

    # -- public operations -------------------------------------------------

    def take_notices(self) -> list[str]:
        """Return and forget the notices the helper sent since the last call.

        The helper rides them on a successful response, so a notice about a
        message that was just sent arrives with the next request, usually the
        next refresh.
        """
        notices, self._notices = self._notices, []
        return notices

    def _collect_notices(self, raw: Any) -> None:
        if type(raw) is not list or not all(isinstance(item, str) for item in raw):
            return self._desync("'notices' must be a list of strings")
        self._notices = (self._notices + list(raw))[-MAX_NOTICES:]

    async def conversations(self) -> list[Conversation]:
        payload: dict[str, Any] = {"op": "conversations"}
        if self._conversations_version and self._conversations_cache is not None:
            payload["if_version"] = self._conversations_version
        response = await self._request(payload)
        raw_version = response.get("version")
        version = raw_version if type(raw_version) is int and raw_version > 0 else 0
        if response.get("unchanged") is True and self._conversations_cache is not None:
            if version:
                self._conversations_version = version
            return list(self._conversations_cache)
        items = response.get("conversations")
        if not isinstance(items, list):
            return self._desync("'conversations' response missing its list")
        parsed = [self._parse_conversation(item) for item in items]
        if version:
            self._conversations_version = version
            self._conversations_cache = parsed
        return list(parsed)

    supports_refresh = True

    async def messages(self, thread_id: str, *, refresh: bool = False) -> list[Message]:
        payload: dict[str, Any] = {"op": "messages", "id": thread_id}
        cached = self._messages_cache.get(thread_id)
        if refresh:
            payload["refresh"] = True
        elif cached is not None:
            payload["if_version"] = cached[0]
        response = await self._request(payload)
        raw_version = response.get("version")
        version = raw_version if type(raw_version) is int and raw_version > 0 else 0
        if response.get("unchanged") is True and cached is not None:
            if version and version != cached[0]:
                self._messages_cache[thread_id] = (version, cached[1])
            return list(cached[1])
        items = response.get("messages")
        if not isinstance(items, list):
            return self._desync("'messages' response missing its list")
        parsed = [self._parse_message(item) for item in items]
        if version:
            self._messages_cache.pop(thread_id, None)
            self._messages_cache[thread_id] = (version, parsed)
            if len(self._messages_cache) > 12:
                oldest = next(iter(self._messages_cache))
                self._messages_cache.pop(oldest, None)
        return list(parsed)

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

    async def open_view_once(self, thread_id: str, message_id: str) -> ViewOnceImage:
        """Open one received view-once photo, which tells its sender.

        The helper sends the "opened" notice before it returns the picture, so
        this is never retried automatically: a timeout may already have counted
        as an opening.  The base64 text is decoded strictly here and dropped;
        only the resulting bytes leave this method, and they are excluded from
        the result's ``repr``.
        """
        response = await self._request(
            {"op": "open_view_once", "id": thread_id, "message_id": message_id}
        )
        raw_image = response.pop("image", None)
        mime = response.get("mime")
        replays_left = response.get("replays_left")
        if not isinstance(raw_image, str) or not raw_image:
            return self._desync("'open_view_once' response missing its image")
        if not isinstance(mime, str) or mime not in VIEW_ONCE_MIMES:
            return self._desync(
                "'open_view_once' response 'mime' must be image/png, "
                "image/jpeg, image/webp, video/mp4 or video/webm"
            )
        if type(replays_left) is not int or replays_left < 0:
            return self._desync(
                "'open_view_once' response 'replays_left' must be a "
                "non-negative int"
            )
        try:
            data = base64.b64decode(raw_image, validate=True)
        except (binascii.Error, ValueError):
            data = b""
        raw_image = ""
        if not data:
            return self._desync(
                "'open_view_once' response image was not valid base64"
            )
        return ViewOnceImage(image=data, mime=mime, replays_left=replays_left)

    async def send_attachment(
        self, thread_id: str, path: str, *, image: bool, view_once: str = ""
    ) -> None:
        abs_path = os.path.abspath(os.path.expanduser(path))
        payload: dict[str, Any] = {
            "op": "attach",
            "id": thread_id,
            "path": abs_path,
            "image": image,
        }
        if view_once:
            payload["view_once"] = view_once
        try:
            await self._request(payload)
        except ProtocolError as exc:
            raise ProtocolError(
                f"{exc} The attachment may already have been delivered — "
                "check the conversation before retrying.",
                unconfirmed=exc.unconfirmed,
                code=exc.code,
                backend_message=exc.backend_message,
                response_error=exc.response_error,
                timed_out=exc.timed_out,
            ) from exc
        except BackendClosedError as exc:
            if self._broken and self._proc is not None:
                raise ProtocolError(
                    f"{exc} The attachment may already have been delivered — "
                    "check the conversation before retrying.",
                    unconfirmed=True,
                ) from exc
            raise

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
                    unconfirmed=payload.get("op") in {"reply", "react", "unsend", "attach"},
                    timed_out=True,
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
                    unconfirmed=payload.get("op") in {"reply", "react", "unsend", "attach"},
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
                    unconfirmed=payload.get("op") in {"reply", "react", "unsend", "attach"},
                )
            try:
                response = json.loads(raw)
            except json.JSONDecodeError as exc:
                self._broken = True
                raise ProtocolError(
                    "protocol desync: response was not valid JSON",
                    unconfirmed=payload.get("op") in {"reply", "react", "unsend", "attach"},
                ) from exc
            if not isinstance(response, dict):
                self._broken = True
                raise ProtocolError(
                    "protocol desync: response was not a JSON object",
                    unconfirmed=payload.get("op") in {"reply", "react", "unsend", "attach"},
                )
            error = response.get("error")
            if error:
                # A well-formed error response keeps the stream in sync. Keep
                # the raw, bounded message and optional code for start()'s
                # classification without changing other operations' text.
                message = _short(str(error))
                code = response.get("code")
                if not isinstance(code, str):
                    code = None
                raise ProtocolError(
                    f"backend error during '{payload['op']}': {message}",
                    code=code,
                    backend_message=message,
                    response_error=True,
                )
            notices = response.pop("notices", None)
            if notices is not None:
                self._collect_notices(notices)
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
        attachment_width, attachment_height = _attachment_dimensions(item)
        timestamp_ms = item.get("timestamp_ms", 0)
        if type(timestamp_ms) is not int or timestamp_ms < 0:
            return self._desync(
                "message 'timestamp_ms' field must be a non-negative int"
            )
        view_once = item.get("view_once", "")
        if not isinstance(view_once, str):
            return self._desync("message 'view_once' field must be a string")
        if view_once not in VIEW_ONCE_STATES:
            # An unknown state is not an error: the photo simply cannot be
            # opened from here, and the label still says what it is.
            view_once = ""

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
            reply_id = raw_reply.get("id", "")
            if not isinstance(reply_id, str):
                return self._desync("message reply_to fields must be strings")
            if len(reply_text) > 120:
                return self._desync("message reply_to preview exceeds 120 characters")
            reply_to = ReplyTo(sender=reply_sender, text=reply_text, id=reply_id)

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
            attachment_width=attachment_width,
            attachment_height=attachment_height,
            view_once=view_once,
        )
