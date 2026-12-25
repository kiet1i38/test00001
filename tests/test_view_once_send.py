"""Tests for staged view-once sending (chip label, F6, send flow, payload).

Covers content-based eligibility (never the file extension), the clickable
`view:` chip label, F6 cycling all eligible items while the composer has
focus, mode persistence across chat switches, unencrypted refusals, the
attach payload with and without the view_once field, confirmed vs
unconfirmed failure handling, mixed ordinary + view-once send order, and
label visibility in compact and narrow layouts.

Every test fakes the clipboard; the real wl-paste / xclip is never run.
"""

from __future__ import annotations

import asyncio
import io
import json
import sys
from pathlib import Path

import pytest
from PIL import Image as PILImage
from rich.text import Text
from textual.widgets import Input, Static

from m_tui.app import MessengerApp
from m_tui.clipboard import MAX_CLIPBOARD_BYTES, ClipboardRunResult
from m_tui.demo import AttachmentError, DemoBackend
from m_tui.models import Conversation
from m_tui.protocol import ProtocolBackend, ProtocolError
from m_tui.staging import (
    StagedViewOnceLabel,
    StagingStore,
    StagingStrip,
    sniff_view_once_kind_bytes,
)

# ---------------------------------------------------------------------------
# Content fixtures
# ---------------------------------------------------------------------------


def _png_bytes() -> bytes:
    img = PILImage.new("RGB", (8, 8), (200, 30, 30))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _jpeg_bytes() -> bytes:
    img = PILImage.new("RGB", (8, 8), (30, 200, 30))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def _webp_bytes() -> bytes:
    img = PILImage.new("RGB", (8, 8), (30, 30, 200))
    buf = io.BytesIO()
    img.save(buf, format="WEBP")
    return buf.getvalue()


def _gif_bytes() -> bytes:
    img = PILImage.new("RGB", (8, 8), (200, 200, 30))
    buf = io.BytesIO()
    img.save(buf, format="GIF")
    return buf.getvalue()


def _mp4_bytes(major: bytes = b"mp42", compat: tuple[bytes, ...] = (b"isom", b"mp42")) -> bytes:
    """Minimal ftyp-first MP4: 24-byte ftyp box plus an empty mdat box."""
    brands = major + b"\x00\x00\x00\x00" + b"".join(compat)
    ftyp = (8 + len(brands)).to_bytes(4, "big") + b"ftyp" + brands
    return ftyp + (8).to_bytes(4, "big") + b"mdat"


PNG_BYTES = _png_bytes()
JPEG_BYTES = _jpeg_bytes()
WEBP_BYTES = _webp_bytes()
GIF_BYTES = _gif_bytes()
MP4_BYTES = _mp4_bytes()

# ---------------------------------------------------------------------------
# Fake clipboard and backends
# ---------------------------------------------------------------------------


def _fail_clipboard_runner(argv, *, timeout=3.0, max_bytes=MAX_CLIPBOARD_BYTES):
    return ClipboardRunResult(returncode=1, stderr=b"clipboard disabled in tests")


def _no_clipboard_which(name: str) -> str | None:
    return None


class RecordingViewOnceBackend(DemoBackend):
    """DemoBackend recording send_attachment calls including the mode."""

    def __init__(self) -> None:
        super().__init__()
        self.attachment_calls: list[tuple[str, str, bool, str]] = []
        self.send_calls: list[tuple[str, str]] = []

    async def send_attachment(
        self, thread_id: str, path: str, *, image: bool, view_once: str = ""
    ) -> None:
        self.attachment_calls.append((thread_id, path, image, view_once))
        await super().send_attachment(
            thread_id, path, image=image, view_once=view_once
        )

    async def send(self, thread_id: str, text: str) -> None:
        self.send_calls.append((thread_id, text))
        await super().send(thread_id, text)


class FailViewOnceBackend(DemoBackend):
    """Raises the given error on every send_attachment call."""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error
        self.attachment_calls: list[tuple[str, str, bool, str]] = []

    async def send_attachment(
        self, thread_id: str, path: str, *, image: bool, view_once: str = ""
    ) -> None:
        self.attachment_calls.append((thread_id, path, image, view_once))
        raise self.error


class BlockingViewOnceBackend(DemoBackend):
    """Blocks send_attachment until released, recording calls."""

    def __init__(self) -> None:
        super().__init__()
        self.attachment_calls: list[tuple[str, str, bool, str]] = []
        self.send_started = asyncio.Event()
        self.send_release = asyncio.Event()

    async def send_attachment(
        self, thread_id: str, path: str, *, image: bool, view_once: str = ""
    ) -> None:
        self.attachment_calls.append((thread_id, path, image, view_once))
        self.send_started.set()
        await self.send_release.wait()
        await super().send_attachment(
            thread_id, path, image=image, view_once=view_once
        )


class MutableEncryptionBackend(RecordingViewOnceBackend):
    """DemoBackend whose conversation list follows a mutable encrypted flag."""

    def __init__(self) -> None:
        super().__init__()
        self.encrypted: dict[str, bool] = {}

    async def conversations(self) -> list[Conversation]:
        return [
            Conversation(
                conversation.id,
                conversation.title,
                conversation.preview,
                self.encrypted.get(conversation.id, conversation.encrypted),
            )
            for conversation in await super().conversations()
        ]


# ---------------------------------------------------------------------------
# App / pilot helpers
# ---------------------------------------------------------------------------


def make_app(backend: DemoBackend, *, refresh: float = 60.0) -> MessengerApp:
    """Create a MessengerApp with ALL clipboard access faked out."""
    app = MessengerApp(backend, demo=True)
    app.AUTO_REFRESH_SECONDS = refresh
    app._resources._clipboard_runner = _fail_clipboard_runner
    app._resources._clipboard_environ = {}
    app._resources._clipboard_which = _no_clipboard_which
    return app


async def settle(pilot, count: int = 4) -> None:
    for _ in range(count):
        await pilot.pause()


async def wait_until(pilot, predicate, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause()
            await asyncio.sleep(0.005)


def static_text(app: MessengerApp, selector: str) -> str:
    content = app.query_one(selector, Static).content
    return content.plain if isinstance(content, Text) else str(content)


def staging_strip(app: MessengerApp) -> StagingStrip:
    return app.query_one("#staging-strip", StagingStrip)


def staged_items(app: MessengerApp, thread_id: str | None = None):
    tid = thread_id if thread_id is not None else app._selected_id
    return app._staging.items(tid)


def view_labels(app: MessengerApp) -> dict[int, StagedViewOnceLabel]:
    return {label.item_id: label for label in app.query(StagedViewOnceLabel)}


async def open_chat(app: MessengerApp, pilot, thread_id: str) -> None:
    """Open a chat by thread id from the inbox."""
    await wait_until(pilot, lambda: len(app._conversation_state.visible_conversations) > 0)
    ids = [str(c.id) for c in app._conversation_state.visible_conversations]
    target_index = ids.index(thread_id)
    inbox = app.query_one("#inbox")
    inbox.focus()
    await settle(pilot)
    current = inbox.index or 0
    while current < target_index:
        await pilot.press("down")
        await settle(pilot, 2)
        current = inbox.index or 0
    while current > target_index:
        await pilot.press("up")
        await settle(pilot, 2)
        current = inbox.index or 0
    await pilot.press("enter")
    await wait_until(pilot, lambda: app._conversation_state.rendered_thread_id == thread_id)
    await settle(pilot)


async def _stage_files(app: MessengerApp, pilot, paths: list[Path]) -> None:
    """Stage files via a Paste event (one path per line)."""
    from textual import events

    composer = app.query_one("#composer", Input)
    composer.focus()
    composer.post_message(events.Paste("\n".join(str(p) for p in paths)))
    await settle(pilot)
    assert composer.value == ""


# ---------------------------------------------------------------------------
# 1. Eligibility by content, never by extension
# ---------------------------------------------------------------------------


def test_sniff_view_once_kind_bytes_rules() -> None:
    assert sniff_view_once_kind_bytes(JPEG_BYTES) == "photo"
    assert sniff_view_once_kind_bytes(PNG_BYTES) == "photo"
    assert sniff_view_once_kind_bytes(WEBP_BYTES) == "photo"
    assert sniff_view_once_kind_bytes(MP4_BYTES) == "video"
    assert sniff_view_once_kind_bytes(GIF_BYTES) == ""
    assert sniff_view_once_kind_bytes(b"plain text content") == ""
    # HEIC/AVIF brands are excluded even inside an ftyp box.
    assert sniff_view_once_kind_bytes(_mp4_bytes(b"heic", (b"heic", b"mp42"))) == ""
    assert sniff_view_once_kind_bytes(_mp4_bytes(b"avif", (b"avif",))) == ""
    # No brand starting with "mp4": the helper's mime sniff would not say
    # video/mp4, so the item is not eligible.
    assert sniff_view_once_kind_bytes(_mp4_bytes(b"isom", (b"iso2",))) == ""
    # Truncated ftyp box.
    assert sniff_view_once_kind_bytes(MP4_BYTES[:12]) == ""


def test_eligibility_by_content_not_extension(tmp_path: Path) -> None:
    store = StagingStore()
    png_named_gif = tmp_path / "holiday.gif"
    png_named_gif.write_bytes(PNG_BYTES)
    gif_named_png = tmp_path / "actually.png"
    gif_named_png.write_bytes(GIF_BYTES)
    mp4_named_png = tmp_path / "clip.png"
    mp4_named_png.write_bytes(MP4_BYTES)
    png_named_mp4 = tmp_path / "photo.mp4"
    png_named_mp4.write_bytes(PNG_BYTES)
    webp_file = tmp_path / "anim.webp"
    webp_file.write_bytes(WEBP_BYTES)
    text_file = tmp_path / "notes.txt"
    text_file.write_text("hello", encoding="utf-8")

    added, refusals = store.stage_paths(
        "t",
        [png_named_gif, gif_named_png, mp4_named_png, png_named_mp4, webp_file, text_file],
    )
    assert refusals == []
    assert len(added) == 6
    by_name = {item.path.name: item for item in added}

    assert by_name["holiday.gif"].view_once_eligible is True
    assert by_name["holiday.gif"].view_once_kind == "photo"
    assert by_name["actually.png"].view_once_eligible is False
    assert by_name["actually.png"].view_once_kind == ""
    assert by_name["clip.png"].view_once_eligible is True
    assert by_name["clip.png"].view_once_kind == "video"
    assert by_name["photo.mp4"].view_once_eligible is True
    assert by_name["photo.mp4"].view_once_kind == "photo"
    assert by_name["anim.webp"].view_once_eligible is True
    assert by_name["notes.txt"].view_once_eligible is False
    assert all(item.view_once == "" for item in added)


# ---------------------------------------------------------------------------
# 2. Chip label click cycles one item
# ---------------------------------------------------------------------------


async def test_chip_label_click_cycles_mode(tmp_path: Path) -> None:
    backend = RecordingViewOnceBackend()
    app = make_app(backend)
    img = tmp_path / "photo.png"
    img.write_bytes(PNG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_chat(app, pilot, "design")
        await _stage_files(app, pilot, [img])

        item = staged_items(app)[0]
        assert item.view_once_eligible is True
        labels = view_labels(app)
        assert item.item_id in labels
        assert "view: normal" in labels[item.item_id].content.plain
        assert not labels[item.item_id].has_class("view-once-active")

        await pilot.click(labels[item.item_id])
        await settle(pilot)
        assert staged_items(app)[0].view_once == "once"
        label = view_labels(app)[item.item_id]
        assert "view: once" in label.content.plain
        assert label.has_class("view-once-active")

        await pilot.click(label)
        await settle(pilot)
        assert staged_items(app)[0].view_once == "replay"
        assert "view: replay" in view_labels(app)[item.item_id].content.plain

        await pilot.click(view_labels(app)[item.item_id])
        await settle(pilot)
        assert staged_items(app)[0].view_once == ""
        assert "view: normal" in view_labels(app)[item.item_id].content.plain


# ---------------------------------------------------------------------------
# 3. F6 cycles all eligible items, composer focused
# ---------------------------------------------------------------------------


async def test_f6_cycles_all_eligible_with_composer_focused(tmp_path: Path) -> None:
    backend = RecordingViewOnceBackend()
    app = make_app(backend)
    png = tmp_path / "a.png"
    png.write_bytes(PNG_BYTES)
    mp4 = tmp_path / "b.mp4"
    mp4.write_bytes(MP4_BYTES)
    txt = tmp_path / "c.txt"
    txt.write_text("doc", encoding="utf-8")

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_chat(app, pilot, "design")
        await _stage_files(app, pilot, [png, mp4, txt])

        composer = app.query_one("#composer", Input)
        composer.focus()
        await settle(pilot)
        assert app.focused is composer

        await pilot.press("f6")
        await settle(pilot)
        assert [i.view_once for i in staged_items(app)] == ["once", "once", ""]

        await pilot.press("f6")
        await settle(pilot)
        assert [i.view_once for i in staged_items(app)] == ["replay", "replay", ""]

        await pilot.press("f6")
        await settle(pilot)
        assert [i.view_once for i in staged_items(app)] == ["", "", ""]

        # F6 takes the next mode after the LAST eligible item's mode and
        # applies it to all: cycle the first chip to replay by click, then
        # F6 (last eligible item is still normal) sets everything to once.
        first_id = staged_items(app)[0].item_id
        # The strip keeps the newest chip in view, so scroll back to the
        # first chip before clicking its label.
        staging_strip(app).scroll_home(animate=False)
        await settle(pilot)
        await pilot.click(view_labels(app)[first_id])
        await settle(pilot)
        await pilot.click(view_labels(app)[first_id])
        await settle(pilot)
        assert [i.view_once for i in staged_items(app)] == ["replay", "", ""]

        composer.focus()
        await pilot.press("f6")
        await settle(pilot)
        assert [i.view_once for i in staged_items(app)] == ["once", "once", ""]


async def test_f6_ignored_while_sending(tmp_path: Path) -> None:
    backend = BlockingViewOnceBackend()
    app = make_app(backend)
    img = tmp_path / "photo.png"
    img.write_bytes(PNG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_chat(app, pilot, "design")
        await _stage_files(app, pilot, [img])
        composer = app.query_one("#composer", Input)
        composer.focus()
        await pilot.press("f6")
        await settle(pilot)
        assert staged_items(app)[0].view_once == "once"

        # Start the send as a task; it blocks inside the backend.
        send_task = asyncio.create_task(app._controllers.send._send_current())
        await asyncio.wait_for(backend.send_started.wait(), timeout=3.0)
        await settle(pilot)
        assert app._composer_state.sending or app._composer_state.transferring

        await pilot.press("f6")
        await settle(pilot)
        # Ignored while sending: the mode must not have cycled to replay.
        assert staged_items(app)[0].view_once == "once"

        backend.send_release.set()
        await asyncio.wait_for(send_task, timeout=5.0)
        await wait_until(pilot, lambda: not app._composer_state.sending and not app._composer_state.transferring)
        await settle(pilot)
        assert len(backend.attachment_calls) == 1
        assert backend.attachment_calls[0][3] == "once"


# ---------------------------------------------------------------------------
# 4. Mode kept when switching chats
# ---------------------------------------------------------------------------


async def test_mode_kept_when_switching_chats(tmp_path: Path) -> None:
    backend = RecordingViewOnceBackend()
    app = make_app(backend)
    img = tmp_path / "photo.png"
    img.write_bytes(PNG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_chat(app, pilot, "design")
        await _stage_files(app, pilot, [img])
        composer = app.query_one("#composer", Input)
        composer.focus()
        await pilot.press("f6")
        await settle(pilot)
        assert staged_items(app, "design")[0].view_once == "once"

        await open_chat(app, pilot, "alice")
        assert app._selected_id == "alice"
        assert staged_items(app, "alice") == []
        assert staged_items(app, "design")[0].view_once == "once"

        await open_chat(app, pilot, "design")
        assert app._selected_id == "design"
        item = staged_items(app, "design")[0]
        assert item.view_once == "once"
        assert "view: once" in view_labels(app)[item.item_id].content.plain


# ---------------------------------------------------------------------------
# 5. Refusals
# ---------------------------------------------------------------------------


async def test_unencrypted_chat_refuses_f6_and_click(tmp_path: Path) -> None:
    backend = RecordingViewOnceBackend()
    app = make_app(backend)
    img = tmp_path / "photo.png"
    img.write_bytes(PNG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_chat(app, pilot, "alice")  # not encrypted
        await _stage_files(app, pilot, [img])
        item = staged_items(app)[0]
        assert item.view_once_eligible is True

        composer = app.query_one("#composer", Input)
        composer.focus()
        await pilot.press("f6")
        await settle(pilot)
        assert "View once works only in encrypted chats." in static_text(app, "#status")
        assert staged_items(app)[0].view_once == ""

        # The chips offer the mode label only where view once works.
        assert view_labels(app) == {}
        assert backend.attachment_calls == []


async def test_f6_without_eligible_items_shows_hint(tmp_path: Path) -> None:
    backend = RecordingViewOnceBackend()
    app = make_app(backend)
    txt = tmp_path / "notes.txt"
    txt.write_text("doc", encoding="utf-8")
    gif = tmp_path / "anim.gif"
    gif.write_bytes(GIF_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_chat(app, pilot, "design")
        await _stage_files(app, pilot, [txt, gif])
        assert all(not i.view_once_eligible for i in staged_items(app))
        assert view_labels(app) == {}

        composer = app.query_one("#composer", Input)
        composer.focus()
        await pilot.press("f6")
        await settle(pilot)
        assert (
            "View once works for JPEG, PNG, WebP and MP4 only."
            in static_text(app, "#status")
        )
        assert all(i.view_once == "" for i in staged_items(app))


async def test_send_refused_when_chat_becomes_unencrypted(tmp_path: Path) -> None:
    """Pre-send re-check: view-once items never send in an unencrypted chat."""
    backend = RecordingViewOnceBackend()
    app = make_app(backend)
    img = tmp_path / "photo.png"
    img.write_bytes(PNG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_chat(app, pilot, "design")
        await _stage_files(app, pilot, [img])
        composer = app.query_one("#composer", Input)
        composer.focus()
        await pilot.press("f6")
        await settle(pilot)
        assert staged_items(app)[0].view_once == "once"

        # The chat loses encryption before the send happens.
        backend._threads["design"].conversation.encrypted = False

        await pilot.press("enter")
        await wait_until(pilot, lambda: not app._composer_state.sending and not app._composer_state.transferring)
        await settle(pilot)

        assert backend.attachment_calls == []
        assert backend.send_calls == []
        remaining = staged_items(app)
        assert len(remaining) == 1
        assert remaining[0].view_once == "once"
        assert "encrypted chats" in static_text(app, "#status")


# ---------------------------------------------------------------------------
# 6. Failure handling: never an ordinary send of the same item
# ---------------------------------------------------------------------------


async def test_confirmed_failure_keeps_item_and_mode_one_attempt(tmp_path: Path) -> None:
    backend = FailViewOnceBackend(RuntimeError("rejected"))
    app = make_app(backend)
    img = tmp_path / "photo.png"
    img.write_bytes(PNG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_chat(app, pilot, "design")
        await _stage_files(app, pilot, [img])
        composer = app.query_one("#composer", Input)
        composer.focus()
        await pilot.press("f6")
        await settle(pilot)
        assert staged_items(app)[0].view_once == "once"

        await pilot.press("enter")
        await wait_until(pilot, lambda: not app._composer_state.sending and not app._composer_state.transferring)
        await settle(pilot)

        # Exactly one send attempt, and it carried the view-once mode.
        assert len(backend.attachment_calls) == 1
        assert backend.attachment_calls[0][3] == "once"
        assert backend.attachment_calls[0][2] is True  # photo sent as image

        # Confirmed failure: item kept, mode still on.
        remaining = staged_items(app)
        assert len(remaining) == 1
        assert remaining[0].view_once == "once"
        status = static_text(app, "#status")
        assert "rejected" in status
        assert "failed" in status.casefold()

        # Retrying sends view-once again, never an ordinary attachment.
        await pilot.press("enter")
        await wait_until(pilot, lambda: not app._composer_state.sending and not app._composer_state.transferring)
        await settle(pilot)
        assert len(backend.attachment_calls) == 2
        assert backend.attachment_calls[1][3] == "once"
        assert staged_items(app)[0].view_once == "once"


async def test_unconfirmed_failure_removes_item(tmp_path: Path) -> None:
    error = ProtocolError("timed out", unconfirmed=True, timed_out=True)
    backend = FailViewOnceBackend(error)
    app = make_app(backend)
    img = tmp_path / "photo.png"
    img.write_bytes(PNG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_chat(app, pilot, "design")
        await _stage_files(app, pilot, [img])
        composer = app.query_one("#composer", Input)
        composer.focus()
        await pilot.press("f6")
        await settle(pilot)
        assert staged_items(app)[0].view_once == "once"

        await pilot.press("enter")
        await wait_until(pilot, lambda: not app._composer_state.sending and not app._composer_state.transferring)
        await settle(pilot)

        assert len(backend.attachment_calls) == 1
        assert backend.attachment_calls[0][3] == "once"
        # Unconfirmed: removed from staging to avoid a duplicate send.
        assert staged_items(app) == []
        assert "unconfirmed" in static_text(app, "#status").casefold()


# ---------------------------------------------------------------------------
# 7. Mixed ordinary + view-once order
# ---------------------------------------------------------------------------


async def test_mixed_ordinary_and_view_once_order(tmp_path: Path) -> None:
    backend = RecordingViewOnceBackend()
    app = make_app(backend)
    txt = tmp_path / "notes.txt"
    txt.write_text("doc", encoding="utf-8")
    png = tmp_path / "photo.png"
    png.write_bytes(PNG_BYTES)
    mp4 = tmp_path / "clip.mp4"
    mp4.write_bytes(MP4_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_chat(app, pilot, "design")
        await _stage_files(app, pilot, [txt, png, mp4])
        items = staged_items(app)
        png_id = items[1].item_id

        # Only the PNG becomes view-once (click its chip label once).
        staging_strip(app).scroll_home(animate=False)
        await settle(pilot)
        await pilot.click(view_labels(app)[png_id])
        await settle(pilot)
        assert [i.view_once for i in staged_items(app)] == ["", "once", ""]

        composer = app.query_one("#composer", Input)
        composer.focus()
        await pilot.press("enter")
        await wait_until(pilot, lambda: not app._composer_state.sending and not app._composer_state.transferring)
        await settle(pilot)

        calls = backend.attachment_calls
        assert len(calls) == 3
        # Staging order preserved; only the PNG carried the mode.
        assert [c[1] for c in calls] == [str(txt), str(png), str(mp4)]
        assert [c[3] for c in calls] == ["", "once", ""]
        # Ordinary items keep their old image flag; the view-once photo is
        # sent with image=True so the helper treats it as a photo.
        assert calls[0][2] is False
        assert calls[1][2] is True
        assert calls[2][2] is False

        # The demo backend recorded the mode and showed a text row.
        assert backend.view_once_sent == [("design", "once", "photo")]
        messages = await backend.messages("design")
        view_once_rows = [m for m in messages if m.text == "[View-once photo sent]"]
        assert len(view_once_rows) == 1
        assert view_once_rows[0].attachment_id == ""

        assert staged_items(app) == []
        assert "view-once" in static_text(app, "#status").casefold()


async def test_shortcut_bar_f6_hint_only_when_encrypted_and_eligible(tmp_path: Path) -> None:
    backend = RecordingViewOnceBackend()
    app = make_app(backend)
    png = tmp_path / "photo.png"
    png.write_bytes(PNG_BYTES)
    txt = tmp_path / "notes.txt"
    txt.write_text("doc", encoding="utf-8")

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_chat(app, pilot, "design")
        await _stage_files(app, pilot, [png])
        composer = app.query_one("#composer", Input)
        composer.focus()
        await settle(pilot)
        assert "F6 view once" in static_text(app, "#shortcuts")

        # Nothing eligible staged: no hint.
        await _stage_files(app, pilot, [txt])
        app._staging.remove_item("design", staged_items(app, "design")[0].item_id)
        app._sync_staging_strip(preserve_pin=False)
        await settle(pilot)
        assert "F6 view once" not in static_text(app, "#shortcuts")

        # Unencrypted chat with an eligible item staged: no hint.
        await open_chat(app, pilot, "alice")
        await _stage_files(app, pilot, [png])
        composer.focus()
        await settle(pilot)
        assert "F6 view once" not in static_text(app, "#shortcuts")


# ---------------------------------------------------------------------------
# 8. Compact and narrow layouts keep the label visible, no extra rows
# ---------------------------------------------------------------------------


async def test_compact_layout_label_visible_one_row(tmp_path: Path) -> None:
    backend = RecordingViewOnceBackend()
    app = make_app(backend)
    img = tmp_path / "photo.png"
    img.write_bytes(PNG_BYTES)

    async with app.run_test(size=(80, 18)) as pilot:
        await settle(pilot)
        await open_chat(app, pilot, "design")
        await _stage_files(app, pilot, [img])
        await settle(pilot)

        strip = staging_strip(app)
        assert strip.has_class("visible")
        assert strip.has_class("compact")
        assert strip.region.height == 1

        item = staged_items(app)[0]
        label = view_labels(app)[item.item_id]
        assert label.region.height == 1
        assert label.styles.display != "none"
        assert "view: normal" in label.content.plain

        composer = app.query_one("#composer", Input)
        composer.focus()
        await pilot.press("f6")
        await settle(pilot)

        strip = staging_strip(app)
        assert strip.region.height == 1  # still no extra rows
        label = view_labels(app)[item.item_id]
        assert label.region.height == 1
        assert label.has_class("view-once-active")
        assert "view: once" in label.content.plain


async def test_narrow_layout_label_visible(tmp_path: Path) -> None:
    backend = RecordingViewOnceBackend()
    app = make_app(backend)
    img = tmp_path / "photo.png"
    img.write_bytes(PNG_BYTES)

    async with app.run_test(size=(60, 24)) as pilot:
        await settle(pilot)
        await open_chat(app, pilot, "design")
        await _stage_files(app, pilot, [img])
        await settle(pilot)

        assert app.screen.has_class("narrow")
        strip = staging_strip(app)
        assert strip.has_class("visible")
        assert not strip.has_class("compact")
        assert strip.region.height <= 3  # thumbnail chip rows, no extra row

        item = staged_items(app)[0]
        label = view_labels(app)[item.item_id]
        assert label.region.height == 1
        assert label.region.width > 0
        assert label.styles.display != "none"
        assert "view: normal" in label.content.plain


async def test_tall_layout_video_chip_stays_one_row(tmp_path: Path) -> None:
    """An MP4 (no thumbnail) chip keeps its single row with the label."""
    backend = RecordingViewOnceBackend()
    app = make_app(backend)
    mp4 = tmp_path / "clip.mp4"
    mp4.write_bytes(MP4_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_chat(app, pilot, "design")
        await _stage_files(app, pilot, [mp4])
        await settle(pilot)

        strip = staging_strip(app)
        assert strip.has_class("visible")
        assert not strip.has_class("compact")
        assert strip.region.height == 1

        item = staged_items(app)[0]
        assert item.view_once_kind == "video"
        label = view_labels(app)[item.item_id]
        assert label.region.height == 1
        assert "view: normal" in label.content.plain


# ---------------------------------------------------------------------------
# 8b. The view label only exists where view once works
# ---------------------------------------------------------------------------


async def test_unencrypted_chat_offers_no_view_label(tmp_path: Path) -> None:
    backend = RecordingViewOnceBackend()
    app = make_app(backend)
    img = tmp_path / "photo.png"
    img.write_bytes(PNG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_chat(app, pilot, "alice")
        await _stage_files(app, pilot, [img])
        await settle(pilot)

        item = staged_items(app)[0]
        assert item.view_once_eligible is True
        assert view_labels(app) == {}

        composer = app.query_one("#composer", Input)
        composer.focus()
        await pilot.press("f6")
        await settle(pilot)

        # F6 keeps its own refusal, and nothing is turned on behind it.
        assert static_text(app, "#status") == "View once works only in encrypted chats."
        assert staged_items(app)[0].view_once == ""
        assert view_labels(app) == {}


async def test_view_label_follows_the_encrypted_flag(tmp_path: Path) -> None:
    backend = MutableEncryptionBackend()
    app = make_app(backend)
    img = tmp_path / "photo.png"
    img.write_bytes(PNG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_chat(app, pilot, "design")
        await _stage_files(app, pilot, [img])
        await settle(pilot)

        item = staged_items(app)[0]
        assert item.item_id in view_labels(app)

        backend.encrypted["design"] = False
        await app._controllers.refresh._refresh_conversations(manual=True)
        await settle(pilot)
        assert view_labels(app) == {}
        assert staged_items(app)[0].view_once == ""

        backend.encrypted["design"] = True
        await app._controllers.refresh._refresh_conversations(manual=True)
        await settle(pilot)
        label = view_labels(app)[item.item_id]
        assert "view: normal" in label.content.plain


async def test_a_mode_already_set_keeps_its_label(tmp_path: Path) -> None:
    backend = MutableEncryptionBackend()
    app = make_app(backend)
    img = tmp_path / "photo.png"
    img.write_bytes(PNG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_chat(app, pilot, "design")
        await _stage_files(app, pilot, [img])
        await settle(pilot)

        composer = app.query_one("#composer", Input)
        composer.focus()
        await pilot.press("f6")
        await settle(pilot)
        item = staged_items(app)[0]
        assert item.view_once == "once"

        backend.encrypted["design"] = False
        await app._controllers.refresh._refresh_conversations(manual=True)
        await settle(pilot)

        label = view_labels(app)[item.item_id]
        assert "view: once" in label.content.plain
        assert label.has_class("view-once-active")

        # Clicking it still refuses, and the mode it shows is untouched.
        await pilot.click(label)
        await settle(pilot)
        assert static_text(app, "#status") == "View once works only in encrypted chats."
        assert staged_items(app)[0].view_once == "once"
        assert "view: once" in view_labels(app)[item.item_id].content.plain


# ---------------------------------------------------------------------------
# 9. Demo backend: records the mode, shows a text row
# ---------------------------------------------------------------------------


async def test_demo_backend_view_once_rows_and_refusals(tmp_path: Path) -> None:
    backend = DemoBackend()
    await backend.start()
    png = tmp_path / "photo.png"
    png.write_bytes(PNG_BYTES)
    mp4 = tmp_path / "clip.mp4"
    mp4.write_bytes(MP4_BYTES)
    gif = tmp_path / "anim.gif"
    gif.write_bytes(GIF_BYTES)

    await backend.send_attachment("design", str(png), image=True, view_once="once")
    await backend.send_attachment("design", str(mp4), image=False, view_once="replay")
    assert backend.view_once_sent == [
        ("design", "once", "photo"),
        ("design", "replay", "video"),
    ]
    messages = await backend.messages("design")
    assert messages[-2].text == "[View-once photo sent]"
    assert messages[-2].attachment_id == ""
    assert messages[-1].text == "[Replay video sent]"
    assert messages[-1].attachment_id == ""

    # Unencrypted chat refuses.
    with pytest.raises(AttachmentError):
        await backend.send_attachment("alice", str(png), image=True, view_once="once")
    # Ineligible content refuses.
    with pytest.raises(AttachmentError):
        await backend.send_attachment("design", str(gif), image=False, view_once="once")
    # Bad mode refuses.
    with pytest.raises(AttachmentError):
        await backend.send_attachment("design", str(png), image=True, view_once="bogus")
    # Ordinary sends are unaffected and record nothing.
    await backend.send_attachment("design", str(png), image=True)
    assert len(backend.view_once_sent) == 2
    await backend.close()


# ---------------------------------------------------------------------------
# 10. Protocol payload with and without the view_once field
# ---------------------------------------------------------------------------


ATTACH_LOG_BODY = '''
import json
import sys

LOG = __LOG_PATH__

def out(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    with open(LOG, "a") as fh:
        fh.write(json.dumps(req) + "\\n")
    out({})
'''


def _make_logging_binary(tmp_path: Path) -> tuple[str, Path]:
    log = tmp_path / "requests.log"
    binary = tmp_path / "m-tui-protocol"
    binary.write_text(
        f"#!{sys.executable}\n"
        + ATTACH_LOG_BODY.replace("__LOG_PATH__", json.dumps(str(log)))
    )
    binary.chmod(0o755)
    return str(binary), log


def _read_log(log_path: Path) -> list[str]:
    if not log_path.exists():
        return []
    return [line for line in log_path.read_text().splitlines() if line.strip()]


async def test_attach_payload_omits_view_once_when_empty(tmp_path: Path) -> None:
    binary, log = _make_logging_binary(tmp_path)
    backend = ProtocolBackend(binary_path=binary)
    await backend.start()
    try:
        await backend.send_attachment("c1", str(tmp_path / "x.png"), image=True)
    finally:
        await backend.close()

    lines = [l for l in _read_log(log) if json.loads(l).get("op") == "attach"]
    assert len(lines) == 1
    # Byte-identical to the pre-view-once payload: no view_once key at all.
    expected = json.dumps(
        {
            "op": "attach",
            "id": "c1",
            "path": str(tmp_path / "x.png"),
            "image": True,
        }
    )
    assert lines[0] == expected


async def test_attach_payload_includes_view_once_when_set(tmp_path: Path) -> None:
    binary, log = _make_logging_binary(tmp_path)
    backend = ProtocolBackend(binary_path=binary)
    await backend.start()
    try:
        await backend.send_attachment(
            "c1", str(tmp_path / "x.png"), image=True, view_once="replay"
        )
    finally:
        await backend.close()

    lines = [l for l in _read_log(log) if json.loads(l).get("op") == "attach"]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload == {
        "op": "attach",
        "id": "c1",
        "path": str(tmp_path / "x.png"),
        "image": True,
        "view_once": "replay",
    }
