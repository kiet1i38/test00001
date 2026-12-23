"""Opt-in live check for one explicitly identified encrypted m-tui thread.

Run from the project root:
    uv run python tools/live_check.py --thread <digits> --expect-title <exact>
    uv run python tools/live_check.py --thread <digits> --expect-title <exact> --send

The default performs only the conversation lookup. ``--send`` sends two short
text messages and two generated fixtures. No conversation data is printed.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
import re
import struct
import sys
import tempfile
from typing import TypeVar
import unicodedata
import zlib

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from m_tui.protocol import ProtocolBackend

T = TypeVar("T")


class LiveCheckError(Exception):
    """A failure whose message is safe to print without backend details."""


async def _attempt(step: str, operation: Callable[[], Awaitable[T]]) -> T:
    try:
        return await operation()
    except Exception as exc:
        raise LiveCheckError(
            f"{step} failed ({type(exc).__name__}); no retry attempted"
        ) from None


@asynccontextmanager
async def _managed_backend() -> AsyncIterator[ProtocolBackend]:
    backend = ProtocolBackend()
    try:
        await _attempt("backend start", backend.start)
    except BaseException:
        try:
            await backend.close()
        except Exception:
            pass
        raise

    try:
        yield backend
    except BaseException:
        try:
            await backend.close()
        except Exception:
            pass
        raise
    else:
        await _attempt("backend close", backend.close)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Check one exact encrypted thread. Nothing is sent unless --send "
            "is explicitly supplied."
        )
    )
    parser.add_argument("--thread", required=True, help="exact numeric thread id")
    parser.add_argument(
        "--expect-title", required=True, help="exact NFC-normalized thread title"
    )
    parser.add_argument(
        "--send",
        action="store_true",
        help="send the greeting, emoji, PNG, and text fixture after matching",
    )
    args = parser.parse_args(argv)

    if re.fullmatch(r"[0-9]+", args.thread) is None:
        parser.error("--thread must contain ASCII digits only")
    if not args.expect_title:
        parser.error("--expect-title must not be empty")
    if unicodedata.normalize("NFC", args.expect_title) != args.expect_title:
        parser.error("--expect-title must be NFC-normalized")
    return args


def _require_exact_thread(
    response: object, thread_id: str, expected_title: str
) -> None:
    if not isinstance(response, dict):
        raise LiveCheckError(
            "conversation match failed (malformed response); no retry attempted"
        )
    items = response.get("conversations")
    if not isinstance(items, list):
        raise LiveCheckError(
            "conversation match failed (missing conversation list); "
            "no retry attempted"
        )

    candidates: list[dict[object, object]] = []
    for item in items:
        if not isinstance(item, dict):
            raise LiveCheckError(
                "conversation match failed (malformed conversation entry); "
                "no retry attempted"
            )
        if item.get("id") == thread_id or item.get("title") == expected_title:
            candidates.append(item)

    if len(candidates) != 1:
        raise LiveCheckError(
            "conversation match failed (expected one unambiguous id/title "
            "candidate); no retry attempted"
        )

    match = candidates[0]
    if match.get("id") != thread_id or match.get("title") != expected_title:
        raise LiveCheckError(
            "conversation match failed (exact id and NFC title required); "
            "no retry attempted"
        )
    if match.get("encrypted") is not True:
        raise LiveCheckError(
            "conversation match failed (encrypted=true required); "
            "no retry attempted"
        )


def _png_chunk(kind: bytes, payload: bytes) -> bytes:
    checksum = zlib.crc32(kind + payload) & 0xFFFFFFFF
    return (
        struct.pack(">I", len(payload))
        + kind
        + payload
        + struct.pack(">I", checksum)
    )


def _write_fixtures(directory: Path) -> tuple[Path, Path]:
    pixels = (
        ((255, 68, 68), (64, 180, 255)),
        ((255, 210, 64), (80, 200, 120)),
    )
    scanlines = b"".join(
        b"\x00" + b"".join(bytes(pixel) for pixel in row) for row in pixels
    )
    header = struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)
    png_data = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(scanlines))
        + _png_chunk(b"IEND", b"")
    )

    png_path = directory / "checkerboard.png"
    text_path = directory / "fixture.txt"
    png_path.write_bytes(png_data)
    text_path.write_text("m-tui live check fixture\n", encoding="utf-8")
    return png_path, text_path


async def run(args: argparse.Namespace) -> None:
    async with _managed_backend() as backend:
        response = await _attempt(
            "conversation lookup",
            lambda: backend._request({"op": "conversations"}),
        )
        _require_exact_thread(response, args.thread, args.expect_title)
        print("OK: exact id, NFC title, and encrypted=true matched once.")

        if not args.send:
            print("OK: dry-run complete; nothing sent.")
            return

        with tempfile.TemporaryDirectory(prefix="m-tui-live-check-") as temp_dir:
            try:
                png_path, text_path = _write_fixtures(Path(temp_dir))
            except Exception as exc:
                raise LiveCheckError(
                    "fixture generation failed "
                    f"({type(exc).__name__}); no retry attempted"
                ) from None

            await _attempt(
                "greeting send",
                lambda: backend.send(args.thread, "m-tui test hello"),
            )
            print("OK: sent one short test greeting.")

            await _attempt(
                "emoji send",
                lambda: backend.send(args.thread, "\U0001f642"),
            )
            print("OK: sent one emoji.")

            await _attempt(
                "PNG attachment send",
                lambda: backend.send_attachment(
                    args.thread, str(png_path), image=True
                ),
            )
            print("OK: sent one generated RGB PNG.")

            await _attempt(
                "text attachment send",
                lambda: backend.send_attachment(
                    args.thread, str(text_path), image=False
                ),
            )
            print("OK: sent one generated text fixture.")

        print("OK: temporary fixtures removed; send check complete.")


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        asyncio.run(run(args))
    except LiveCheckError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, asyncio.CancelledError):
        print("ERROR: interrupted; no retry attempted", file=sys.stderr)
        return 130
    except Exception as exc:
        print(
            "ERROR: live check failed "
            f"({type(exc).__name__}); no retry attempted",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
