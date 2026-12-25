"""Headless Textual pilot tests for paste-to-stage attachments.

Covers staging via Paste events and Ctrl+V clipboard reads, the staging
strip UI (remove button, Backspace-on-empty, Esc clear), send ordering
with staged attachments, mid-send failure handling (confirmed vs
unconfirmed), per-chat staging isolation, double-Enter protection, temp
file cleanup vs real file safety, plain-text paste passthrough, and
layout behavior at small terminal sizes.

Every test injects fake clipboard runners/environ/which so the real
wl-paste / xclip / user clipboard are never executed.
"""

from __future__ import annotations

import asyncio
import io
import os
import stat
from pathlib import Path

import pytest
from PIL import Image as PILImage
from rich.text import Text
from textual import events
from textual.widgets import Input, Static

from m_tui.app import ConversationView, MessengerApp
from m_tui.clipboard import MAX_CLIPBOARD_BYTES, ClipboardRunResult
from m_tui.demo import DemoBackend
from m_tui.protocol import ProtocolError
from m_tui.staging import (
    MAX_STAGED_ATTACHMENTS,
    StagedRemoveButton,
    StagingStrip,
)

# ---------------------------------------------------------------------------
# Image fixtures (tiny valid files generated in memory with PIL)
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


PNG_BYTES = _png_bytes()
JPEG_BYTES = _jpeg_bytes()
WEBP_BYTES = _webp_bytes()

# ---------------------------------------------------------------------------
# Fake clipboard helpers
# ---------------------------------------------------------------------------

WAYLAND_ENV = {"WAYLAND_DISPLAY": "wayland-0"}


def _wayland_which(name: str) -> str | None:
    return "/usr/bin/wl-paste" if name == "wl-paste" else None


def _no_clipboard_which(name: str) -> str | None:
    return None


def _make_runner(responses: dict[tuple[str, ...], ClipboardRunResult]):
    """Build a fake clipboard runner keyed by exact argv tuples."""
    calls: list[tuple[str, ...]] = []

    def runner(argv, *, timeout=3.0, max_bytes=MAX_CLIPBOARD_BYTES):
        key = tuple(argv)
        calls.append(key)
        if key in responses:
            return responses[key]
        return ClipboardRunResult(returncode=1, stderr=b"unexpected argv")

    return runner, calls


def _wl_list_key() -> tuple[str, ...]:
    return ("wl-paste", "--list-types")


def _wl_read_key(mime: str) -> tuple[str, ...]:
    return ("wl-paste", "--no-newline", "--type", mime)


def _image_only_responses(image_bytes: bytes, mime: str = "image/png"):
    return {
        _wl_list_key(): ClipboardRunResult(returncode=0, stdout=f"{mime}\n".encode()),
        _wl_read_key(mime): ClipboardRunResult(returncode=0, stdout=image_bytes),
    }


def _text_only_responses(text: str):
    return {
        _wl_list_key(): ClipboardRunResult(returncode=0, stdout=b"text/plain\n"),
        _wl_read_key("text/plain"): ClipboardRunResult(
            returncode=0, stdout=text.encode("utf-8")
        ),
    }


def _uri_list_responses(paths: list[Path]):
    payload = "".join(f"file://{p}\n" for p in paths).encode("utf-8")
    return {
        _wl_list_key(): ClipboardRunResult(returncode=0, stdout=b"text/uri-list\n"),
        _wl_read_key("text/uri-list"): ClipboardRunResult(
            returncode=0, stdout=payload
        ),
    }


def _gnome_copied_responses(paths: list[Path]):
    payload = ("copy\n" + "".join(f"file://{p}\n" for p in paths)).encode("utf-8")
    return {
        _wl_list_key(): ClipboardRunResult(
            returncode=0, stdout=b"x-special/gnome-copied-files\n"
        ),
        _wl_read_key("x-special/gnome-copied-files"): ClipboardRunResult(
            returncode=0, stdout=payload
        ),
    }


def _browser_html_plus_image_responses(image_bytes: bytes):
    return {
        _wl_list_key(): ClipboardRunResult(
            returncode=0, stdout=b"text/html\nimage/png\n"
        ),
        _wl_read_key("image/png"): ClipboardRunResult(
            returncode=0, stdout=image_bytes
        ),
    }


def _office_text_plus_image_responses(text: str, image_bytes: bytes):
    return {
        _wl_list_key(): ClipboardRunResult(
            returncode=0, stdout=b"text/plain\nimage/png\n"
        ),
        _wl_read_key("text/plain"): ClipboardRunResult(
            returncode=0, stdout=text.encode("utf-8")
        ),
        _wl_read_key("image/png"): ClipboardRunResult(
            returncode=0, stdout=image_bytes
        ),
    }


# ---------------------------------------------------------------------------
# Recording / blocking / failing backends
# ---------------------------------------------------------------------------


class RecordingBackend(DemoBackend):
    """DemoBackend that records every send-type call in order."""

    def __init__(self) -> None:
        super().__init__()
        self.events: list[tuple] = []

    async def send_attachment(self, thread_id: str, path: str, *, image: bool) -> None:
        self.events.append(("send_attachment", thread_id, path, image))
        await super().send_attachment(thread_id, path, image=image)

    async def send(self, thread_id: str, text: str) -> None:
        self.events.append(("send", thread_id, text))
        await super().send(thread_id, text)

    async def reply(self, thread_id: str, message_id: str, text: str) -> None:
        self.events.append(("reply", thread_id, message_id, text))
        await super().reply(thread_id, message_id, text)


class BlockingSendBackend(DemoBackend):
    """Blocks the first send_attachment until released."""

    def __init__(self) -> None:
        super().__init__()
        self.attachment_calls: list[tuple[str, str, bool]] = []
        self.send_started = asyncio.Event()
        self.send_release = asyncio.Event()

    async def send_attachment(self, thread_id: str, path: str, *, image: bool) -> None:
        self.attachment_calls.append((thread_id, path, image))
        self.send_started.set()
        await self.send_release.wait()
        await super().send_attachment(thread_id, path, image=image)


class FailOnNthAttachmentBackend(DemoBackend):
    """Raises a given error on the Nth send_attachment call (1-indexed)."""

    def __init__(self, fail_on_call: int, error: Exception) -> None:
        super().__init__()
        self.fail_on_call = fail_on_call
        self.error = error
        self.attachment_calls: list[tuple[str, str, bool]] = []
        self.send_calls: list[tuple[str, str]] = []

    async def send_attachment(self, thread_id: str, path: str, *, image: bool) -> None:
        self.attachment_calls.append((thread_id, path, image))
        if len(self.attachment_calls) == self.fail_on_call:
            raise self.error
        await super().send_attachment(thread_id, path, image=image)

    async def send(self, thread_id: str, text: str) -> None:
        self.send_calls.append((thread_id, text))
        await super().send(thread_id, text)


# ---------------------------------------------------------------------------
# App / pilot helpers
# ---------------------------------------------------------------------------


def make_app(
    backend: DemoBackend,
    *,
    refresh: float = 60.0,
    clipboard_runner=None,
    clipboard_environ: dict | None = None,
    clipboard_which=None,
) -> MessengerApp:
    """Create a MessengerApp with ALL clipboard access faked out.

    The real wl-paste / xclip / user clipboard are never touched.
    """
    app = MessengerApp(backend, demo=True)
    app.AUTO_REFRESH_SECONDS = refresh
    app._resources._clipboard_runner = clipboard_runner
    app._resources._clipboard_environ = (
        clipboard_environ if clipboard_environ is not None else {}
    )
    app._resources._clipboard_which = (
        clipboard_which if clipboard_which is not None else _no_clipboard_which
    )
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


async def open_chat(app: MessengerApp, pilot, thread_id: str = "alice") -> None:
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


async def open_alice(app: MessengerApp, pilot) -> None:
    """Open the first conversation (alice) - the common case."""
    await wait_until(pilot, lambda: len(app._conversation_state.visible_conversations) > 0)
    app.query_one("#inbox").focus()
    await settle(pilot)
    await pilot.press("enter")
    await wait_until(pilot, lambda: app._conversation_state.rendered_thread_id == "alice")
    await settle(pilot)


async def _paste_paths(app: MessengerApp, pilot, text: str) -> None:
    """Post a Paste event carrying file path(s).

    ComposerInput._on_paste calls event.prevent_default() when paths are
    staged, so Input._on_paste never inserts the path text. The composer
    must remain empty.
    """
    composer = app.query_one("#composer", Input)
    composer.focus()
    composer.post_message(events.Paste(text))
    await settle(pilot)
    assert composer.value == ""


async def _paste_text(app: MessengerApp, pilot, text: str) -> None:
    """Post a Paste event with plain text (expected to be inserted)."""
    composer = app.query_one("#composer", Input)
    composer.focus()
    composer.post_message(events.Paste(text))
    await settle(pilot)


async def _stage_files(app: MessengerApp, pilot, paths: list[Path]) -> None:
    """Stage multiple files via a Paste event (one path per line)."""
    await _paste_paths(app, pilot, "\n".join(str(p) for p in paths))


# ---------------------------------------------------------------------------
# 1. Stage via Paste event
# ---------------------------------------------------------------------------


async def test_paste_event_single_png_stages_without_sending(tmp_path: Path) -> None:
    """Paste event with one existing PNG stages it; no send; strip visible."""
    backend = RecordingBackend()
    app = make_app(backend)
    img = tmp_path / "photo one.png"
    img.write_bytes(PNG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)

        await _paste_paths(app, pilot, str(img))

        items = staged_items(app)
        assert len(items) == 1
        assert items[0].path == img
        assert items[0].send_as_image is True
        assert items[0].has_thumbnail is True
        assert items[0].is_temp is False

        assert backend.events == []
        assert composer.value == ""

        strip = staging_strip(app)
        assert strip.has_class("visible")

        shortcuts = static_text(app, "#shortcuts")
        assert "Enter send" in shortcuts
        assert "Backspace on empty box removes last" in shortcuts
        assert "Esc clear" in shortcuts

        assert "Staged" in static_text(app, "#status")

        await wait_until(pilot, lambda: items[0].thumbnail is not None, timeout=5.0)


async def test_paste_event_multiple_files_all_staged_in_order(tmp_path: Path) -> None:
    """Paste with multiple files (newline, space, quoted, file://) stages all."""
    backend = RecordingBackend()
    app = make_app(backend)
    f1 = tmp_path / "alpha.png"
    f1.write_bytes(PNG_BYTES)
    f2 = tmp_path / "beta.jpg"
    f2.write_bytes(JPEG_BYTES)
    f3 = tmp_path / "gamma.txt"
    f3.write_text("hello", encoding="utf-8")
    f4 = tmp_path / "delta.webp"
    f4.write_bytes(WEBP_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)

        # One per line.
        await _paste_paths(app, pilot, f"{f1}\n{f2}")
        items = staged_items(app)
        assert [i.path for i in items] == [f1, f2]

        # Space-separated (no spaces in filenames for shlex to split).
        await _paste_paths(app, pilot, f"{f3} {f4}")
        items = staged_items(app)
        assert len(items) == 4

        # Quoted path with spaces.
        f5 = tmp_path / "epsilon file.png"
        f5.write_bytes(PNG_BYTES)
        await _paste_paths(app, pilot, f'"{f5}"')
        items = staged_items(app)
        assert len(items) == 5
        assert items[-1].path == f5

        # file:// URI percent-decoded.
        f6 = tmp_path / "zeta file.jpg"
        f6.write_bytes(JPEG_BYTES)
        encoded = str(f6).replace(" ", "%20")
        await _paste_paths(app, pilot, f"file://{encoded}")
        items = staged_items(app)
        assert len(items) == 6
        assert items[-1].path == f6

        assert [i.path for i in items] == [f1, f2, f3, f4, f5, f6]
        assert backend.events == []


async def test_paste_event_11th_item_refused(tmp_path: Path) -> None:
    """Staging an 11th item is refused with 'At most 10'; 10 remain."""
    backend = RecordingBackend()
    app = make_app(backend)
    files = []
    for i in range(12):
        f = tmp_path / f"file_{i:02d}.txt"
        f.write_text(f"content {i}", encoding="utf-8")
        files.append(f)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)

        await _paste_paths(app, pilot, "\n".join(str(f) for f in files[:10]))
        assert len(staged_items(app)) == MAX_STAGED_ATTACHMENTS

        await _paste_paths(app, pilot, str(files[10]))
        assert len(staged_items(app)) == MAX_STAGED_ATTACHMENTS
        assert "At most 10" in static_text(app, "#status")

        await _paste_paths(app, pilot, str(files[11]))
        assert len(staged_items(app)) == MAX_STAGED_ATTACHMENTS
        assert "At most 10" in static_text(app, "#status")


async def test_paste_event_validation_refusals(tmp_path: Path) -> None:
    """Empty, oversized, unreadable, directory files are refused with reasons."""
    backend = RecordingBackend()
    app = make_app(backend)

    empty = tmp_path / "empty.txt"
    empty.write_bytes(b"")

    big = tmp_path / "big.bin"
    with big.open("wb") as stream:
        stream.truncate(16 * 1024 * 1024 + 1)

    unreadable = tmp_path / "unreadable.txt"
    unreadable.write_text("secret", encoding="utf-8")
    unreadable.chmod(0o000)

    good = tmp_path / "good.txt"
    good.write_text("fine", encoding="utf-8")

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)

        await _paste_paths(app, pilot, str(empty))
        assert len(staged_items(app)) == 0
        assert "empty" in static_text(app, "#status").casefold()

        await _paste_paths(app, pilot, str(big))
        assert len(staged_items(app)) == 0
        assert "16 MiB" in static_text(app, "#status")

        if os.geteuid() != 0:
            await _paste_paths(app, pilot, str(unreadable))
            assert len(staged_items(app)) == 0
            status = static_text(app, "#status").casefold()
            assert "cannot be read" in status or "cannot be accessed" in status
        unreadable.chmod(0o600)

        # Directory via Paste: parse_pasted_file_paths filters non-regular
        # files, so the path stays as text (like missing files). Directory
        # refusal via validate_upload_path is covered by the Ctrl+V uri-list
        # test below.
        await _paste_text(app, pilot, str(tmp_path))
        assert len(staged_items(app)) == 0
        assert composer.value == str(tmp_path)
        composer.value = ""
        await settle(pilot)

        # Missing file path: parse returns None, so it stays as text.
        await _paste_text(app, pilot, str(tmp_path / "missing.txt"))
        assert len(staged_items(app)) == 0
        assert composer.value == str(tmp_path / "missing.txt")
        composer.value = ""
        await settle(pilot)

        await _paste_paths(app, pilot, str(good))
        assert len(staged_items(app)) == 1


async def test_ctrl_v_directory_and_missing_via_uri_list(tmp_path: Path) -> None:
    """Ctrl+V uri-list with directory/missing: only valid files staged."""
    backend = RecordingBackend()
    app = make_app(backend)
    good = tmp_path / "good.txt"
    good.write_text("fine", encoding="utf-8")

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)

        payload = (
            f"file://{tmp_path}\n"
            f"file://{tmp_path / 'missing.txt'}\n"
            f"file://{good}\n"
        ).encode("utf-8")
        responses = {
            _wl_list_key(): ClipboardRunResult(
                returncode=0, stdout=b"text/uri-list\n"
            ),
            _wl_read_key("text/uri-list"): ClipboardRunResult(
                returncode=0, stdout=payload
            ),
        }
        runner, _ = _make_runner(responses)
        app._resources._clipboard_runner = runner
        app._resources._clipboard_environ = WAYLAND_ENV
        app._resources._clipboard_which = _wayland_which

        composer = app.query_one("#composer", Input)
        composer.focus()
        await pilot.press("ctrl+v")
        await wait_until(pilot, lambda: len(staged_items(app)) >= 1)
        await settle(pilot)

        items = staged_items(app)
        assert len(items) == 1
        assert items[0].path == good
        status = static_text(app, "#status")
        assert "regular file" in status or "does not exist" in status


# ---------------------------------------------------------------------------
# 1b. Ctrl+V clipboard staging
# ---------------------------------------------------------------------------


async def test_ctrl_v_image_png_stages_temp_file(tmp_path: Path) -> None:
    """Ctrl+V with image/png clipboard stages a temp pasted-N.png file."""
    responses = _image_only_responses(PNG_BYTES, "image/png")
    runner, _ = _make_runner(responses)
    backend = RecordingBackend()
    app = make_app(
        backend,
        clipboard_runner=runner,
        clipboard_environ=WAYLAND_ENV,
        clipboard_which=_wayland_which,
    )

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.focus()
        await settle(pilot)

        await pilot.press("ctrl+v")
        await wait_until(pilot, lambda: len(staged_items(app)) == 1)
        await settle(pilot)

        items = staged_items(app)
        item = items[0]
        assert item.is_temp is True
        assert item.path.name == "pasted-1.png"
        assert item.send_as_image is True
        assert item.has_thumbnail is True

        dir_mode = stat.S_IMODE(item.path.parent.stat().st_mode)
        assert dir_mode == 0o700
        file_mode = stat.S_IMODE(item.path.stat().st_mode)
        assert file_mode == 0o600

        assert composer.has_focus
        assert staging_strip(app).has_class("visible")
        await wait_until(pilot, lambda: item.thumbnail is not None, timeout=5.0)
        assert backend.events == []


async def test_ctrl_v_browser_html_plus_image_stages_image(tmp_path: Path) -> None:
    """Ctrl+V with text/html + image/png (browser) stages the image."""
    responses = _browser_html_plus_image_responses(PNG_BYTES)
    runner, _ = _make_runner(responses)
    backend = RecordingBackend()
    app = make_app(
        backend,
        clipboard_runner=runner,
        clipboard_environ=WAYLAND_ENV,
        clipboard_which=_wayland_which,
    )

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.focus()
        await settle(pilot)

        await pilot.press("ctrl+v")
        await wait_until(pilot, lambda: len(staged_items(app)) == 1)
        await settle(pilot)

        items = staged_items(app)
        assert items[0].is_temp is True
        assert items[0].send_as_image is True
        assert composer.value == ""


async def test_ctrl_v_on_conversation_view_stages_image(tmp_path: Path) -> None:
    """Ctrl+V while #conversation has focus also stages clipboard image."""
    responses = _image_only_responses(JPEG_BYTES, "image/jpeg")
    runner, _ = _make_runner(responses)
    backend = RecordingBackend()
    app = make_app(
        backend,
        clipboard_runner=runner,
        clipboard_environ=WAYLAND_ENV,
        clipboard_which=_wayland_which,
    )

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)
        assert view.has_focus

        await pilot.press("ctrl+v")
        await wait_until(pilot, lambda: len(staged_items(app)) == 1)
        await settle(pilot)

        items = staged_items(app)
        assert items[0].is_temp is True
        assert items[0].path.name == "pasted-1.jpg"
        composer = app.query_one("#composer", Input)
        assert composer.has_focus


async def test_ctrl_v_uri_list_stages_files(tmp_path: Path) -> None:
    """Ctrl+V with text/uri-list stages the referenced files."""
    f1 = tmp_path / "doc one.txt"
    f1.write_text("alpha", encoding="utf-8")
    f2 = tmp_path / "doc two.txt"
    f2.write_text("beta", encoding="utf-8")
    responses = _uri_list_responses([f1, f2])
    runner, _ = _make_runner(responses)
    backend = RecordingBackend()
    app = make_app(
        backend,
        clipboard_runner=runner,
        clipboard_environ=WAYLAND_ENV,
        clipboard_which=_wayland_which,
    )

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.focus()
        await settle(pilot)

        await pilot.press("ctrl+v")
        await wait_until(pilot, lambda: len(staged_items(app)) == 2)
        await settle(pilot)

        items = staged_items(app)
        assert [i.path for i in items] == [f1, f2]
        assert all(not i.is_temp for i in items)
        assert backend.events == []


async def test_ctrl_v_gnome_copied_files_stages_files(tmp_path: Path) -> None:
    """Ctrl+V with x-special/gnome-copied-files stages the files."""
    f1 = tmp_path / "gnome file.txt"
    f1.write_text("gamma", encoding="utf-8")
    responses = _gnome_copied_responses([f1])
    runner, _ = _make_runner(responses)
    backend = RecordingBackend()
    app = make_app(
        backend,
        clipboard_runner=runner,
        clipboard_environ=WAYLAND_ENV,
        clipboard_which=_wayland_which,
    )

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.focus()
        await settle(pilot)

        await pilot.press("ctrl+v")
        await wait_until(pilot, lambda: len(staged_items(app)) == 1)
        await settle(pilot)

        items = staged_items(app)
        assert items[0].path == f1
        assert items[0].is_temp is False


async def test_ctrl_v_office_text_plus_image_inserts_text(tmp_path: Path) -> None:
    """Ctrl+V with text/plain + image/png (office) inserts text, no staging."""
    responses = _office_text_plus_image_responses("office caption", PNG_BYTES)
    runner, calls = _make_runner(responses)
    backend = RecordingBackend()
    app = make_app(
        backend,
        clipboard_runner=runner,
        clipboard_environ=WAYLAND_ENV,
        clipboard_which=_wayland_which,
    )

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.focus()
        composer.value = "draft "
        composer.cursor_position = len(composer.value)
        await settle(pilot)

        await pilot.press("ctrl+v")
        await wait_until(pilot, lambda: "office caption" in composer.value)
        await settle(pilot)

        assert composer.value == "draft office caption"
        assert len(staged_items(app)) == 0
        assert _wl_read_key("image/png") not in calls


async def test_ctrl_v_text_only_inserts_and_preserves_draft(tmp_path: Path) -> None:
    """Ctrl+V with text/plain only inserts text at cursor, keeps draft."""
    responses = _text_only_responses("pasted words")
    runner, _ = _make_runner(responses)
    backend = RecordingBackend()
    app = make_app(
        backend,
        clipboard_runner=runner,
        clipboard_environ=WAYLAND_ENV,
        clipboard_which=_wayland_which,
    )

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.focus()
        composer.value = "hello "
        composer.cursor_position = len(composer.value)
        await settle(pilot)

        await pilot.press("ctrl+v")
        await wait_until(pilot, lambda: "pasted words" in composer.value)
        await settle(pilot)

        assert composer.value == "hello pasted words"
        assert len(staged_items(app)) == 0
        assert app._composer_state.drafts.get("alice") == "hello pasted words"


async def test_ctrl_v_unavailable_clipboard_falls_back_to_app_clipboard(
    tmp_path: Path,
) -> None:
    """Ctrl+V with no clipboard tool falls back to Textual's app.clipboard."""
    backend = RecordingBackend()
    app = make_app(
        backend,
        clipboard_runner=None,
        clipboard_environ={},
        clipboard_which=_no_clipboard_which,
    )

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.focus()
        await settle(pilot)

        app._clipboard = "internal clipboard text"

        await pilot.press("ctrl+v")
        await wait_until(
            pilot, lambda: "internal clipboard text" in composer.value
        )
        await settle(pilot)

        assert composer.value == "internal clipboard text"
        assert len(staged_items(app)) == 0


# ---------------------------------------------------------------------------
# 2. Remove, Backspace on empty box, Esc clear
# ---------------------------------------------------------------------------


async def test_remove_button_removes_only_middle_item(tmp_path: Path) -> None:
    """Clicking x on the middle of 3 staged items removes only that one."""
    backend = RecordingBackend()
    app = make_app(backend)
    files = []
    for name in ("first.png", "second.jpg", "third.txt"):
        f = tmp_path / name
        if name.endswith(".png"):
            f.write_bytes(PNG_BYTES)
        elif name.endswith(".jpg"):
            f.write_bytes(JPEG_BYTES)
        else:
            f.write_text("third", encoding="utf-8")
        files.append(f)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        await _stage_files(app, pilot, files)
        assert len(staged_items(app)) == 3

        items_before = staged_items(app)
        middle_id = items_before[1].item_id
        middle_path = items_before[1].path

        strip = staging_strip(app)
        buttons = {b.item_id: b for b in strip.query(StagedRemoveButton)}
        assert middle_id in buttons
        await pilot.click(buttons[middle_id])
        await settle(pilot)

        items_after = staged_items(app)
        assert len(items_after) == 2
        assert [i.path for i in items_after] == [files[0], files[2]]
        assert middle_path.exists()
        assert files[0].exists()
        assert files[2].exists()
        assert "Removed" in static_text(app, "#status")


async def test_remove_button_deletes_temp_file(tmp_path: Path) -> None:
    """Clicking x on a temp (clipboard) item deletes its temp file."""
    responses = _image_only_responses(PNG_BYTES, "image/png")
    runner, _ = _make_runner(responses)
    backend = RecordingBackend()
    app = make_app(
        backend,
        clipboard_runner=runner,
        clipboard_environ=WAYLAND_ENV,
        clipboard_which=_wayland_which,
    )

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.focus()
        await settle(pilot)

        await pilot.press("ctrl+v")
        await wait_until(pilot, lambda: len(staged_items(app)) == 1)
        await settle(pilot)

        item = staged_items(app)[0]
        temp_path = item.path
        assert temp_path.exists()
        assert item.is_temp

        strip = staging_strip(app)
        button = strip.query(StagedRemoveButton).first()
        await pilot.click(button)
        await settle(pilot)

        assert len(staged_items(app)) == 0
        assert not temp_path.exists()
        assert not staging_strip(app).has_class("visible")


async def test_backspace_on_nonempty_composer_deletes_char_keeps_staged(
    tmp_path: Path,
) -> None:
    """Backspace with text in composer deletes a char; staged items kept."""
    backend = RecordingBackend()
    app = make_app(backend)
    f1 = tmp_path / "a.png"
    f1.write_bytes(PNG_BYTES)
    f2 = tmp_path / "b.png"
    f2.write_bytes(PNG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        await _stage_files(app, pilot, [f1, f2])
        assert len(staged_items(app)) == 2

        composer = app.query_one("#composer", Input)
        composer.focus()
        composer.value = "abc"
        composer.cursor_position = 3
        await settle(pilot)

        await pilot.press("backspace")
        await settle(pilot)

        assert composer.value == "ab"
        assert len(staged_items(app)) == 2


async def test_backspace_on_empty_composer_removes_last_staged(
    tmp_path: Path,
) -> None:
    """Backspace on empty composer removes only the last staged item."""
    backend = RecordingBackend()
    app = make_app(backend)
    files = []
    for i in range(3):
        f = tmp_path / f"item_{i}.png"
        f.write_bytes(PNG_BYTES)
        files.append(f)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        await _stage_files(app, pilot, files)
        assert len(staged_items(app)) == 3

        composer = app.query_one("#composer", Input)
        composer.focus()
        assert composer.value == ""
        await settle(pilot)

        await pilot.press("backspace")
        await settle(pilot)

        items = staged_items(app)
        assert len(items) == 2
        assert [i.path for i in items] == [files[0], files[1]]
        assert all(f.exists() for f in files)
        assert "Removed" in static_text(app, "#status")

        await pilot.press("backspace")
        await settle(pilot)
        items = staged_items(app)
        assert len(items) == 1
        assert items[0].path == files[0]

        await pilot.press("backspace")
        await settle(pilot)
        assert len(staged_items(app)) == 0
        assert not staging_strip(app).has_class("visible")

        await pilot.press("backspace")
        await settle(pilot)
        assert composer.value == ""


async def test_backspace_on_empty_composer_deletes_temp_file(tmp_path: Path) -> None:
    """Backspace removing a temp staged item deletes its temp file."""
    responses = _image_only_responses(PNG_BYTES, "image/png")
    runner, _ = _make_runner(responses)
    backend = RecordingBackend()
    app = make_app(
        backend,
        clipboard_runner=runner,
        clipboard_environ=WAYLAND_ENV,
        clipboard_which=_wayland_which,
    )

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.focus()
        await settle(pilot)

        await pilot.press("ctrl+v")
        await wait_until(pilot, lambda: len(staged_items(app)) == 1)
        await settle(pilot)

        item = staged_items(app)[0]
        temp_path = item.path
        assert temp_path.exists()

        composer.value = ""
        composer.focus()
        await settle(pilot)
        await pilot.press("backspace")
        await settle(pilot)

        assert len(staged_items(app)) == 0
        assert not temp_path.exists()


async def test_escape_clears_staged_preserves_draft_and_reply(tmp_path: Path) -> None:
    """Esc with staged items clears all, keeps draft and reply target."""
    backend = RecordingBackend()
    app = make_app(backend)
    files = []
    for i in range(2):
        f = tmp_path / f"esc_{i}.png"
        f.write_bytes(PNG_BYTES)
        files.append(f)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)

        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)
        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id is not None)
        await settle(pilot)
        await pilot.press("r")
        await wait_until(pilot, lambda: app._composer_state.reply_target is not None)
        await settle(pilot)
        reply_target_before = app._composer_state.reply_target

        # Stage files first, THEN set the draft.
        await _stage_files(app, pilot, files)
        assert len(staged_items(app)) == 2
        assert staging_strip(app).has_class("visible")

        composer = app.query_one("#composer", Input)
        composer.focus()
        composer.value = "my draft text"
        await settle(pilot)

        # Esc while composer focused: app-level binding fires action_back.
        await pilot.press("escape")
        await settle(pilot)

        assert len(staged_items(app)) == 0
        assert not staging_strip(app).has_class("visible")
        assert composer.value == "my draft text"
        assert app._composer_state.reply_target == reply_target_before
        assert "cleared" in static_text(app, "#status").casefold()
        assert all(f.exists() for f in files)


async def test_escape_clears_temp_files(tmp_path: Path) -> None:
    """Esc clear deletes temp files from clipboard staging."""
    responses = _image_only_responses(PNG_BYTES, "image/png")
    runner, _ = _make_runner(responses)
    backend = RecordingBackend()
    app = make_app(
        backend,
        clipboard_runner=runner,
        clipboard_environ=WAYLAND_ENV,
        clipboard_which=_wayland_which,
    )

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.focus()
        await settle(pilot)

        await pilot.press("ctrl+v")
        await wait_until(pilot, lambda: len(staged_items(app)) == 1)
        await pilot.press("ctrl+v")
        await wait_until(pilot, lambda: len(staged_items(app)) == 2)
        await settle(pilot)

        temp_paths = [i.path for i in staged_items(app)]
        assert all(p.exists() for p in temp_paths)
        assert all(i.is_temp for i in staged_items(app))

        composer.value = "keep me"
        await settle(pilot)
        await pilot.press("escape")
        await settle(pilot)

        assert len(staged_items(app)) == 0
        assert all(not p.exists() for p in temp_paths)
        assert composer.value == "keep me"


# ---------------------------------------------------------------------------
# 3. Send order, text after, reply with staged items
# ---------------------------------------------------------------------------


async def test_send_order_attachments_then_text(tmp_path: Path) -> None:
    """Enter sends staged attachments in order, then the typed text."""
    backend = RecordingBackend()
    app = make_app(backend)

    jpg = tmp_path / "photo.jpg"
    jpg.write_bytes(JPEG_BYTES)
    txt = tmp_path / "notes.txt"
    txt.write_text("document body", encoding="utf-8")
    png = tmp_path / "image.png"
    png.write_bytes(PNG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        await _stage_files(app, pilot, [jpg, txt, png])
        assert len(staged_items(app)) == 3

        items = staged_items(app)
        assert items[0].send_as_image is True
        assert items[1].send_as_image is False
        assert items[2].send_as_image is True

        composer = app.query_one("#composer", Input)
        composer.focus()
        composer.value = "caption text"
        await settle(pilot)

        await pilot.press("enter")
        await wait_until(pilot, lambda: not app._composer_state.sending and not app._composer_state.transferring)
        await settle(pilot)

        assert len(backend.events) == 4
        assert backend.events[0] == ("send_attachment", "alice", str(jpg), True)
        assert backend.events[1] == ("send_attachment", "alice", str(txt), False)
        assert backend.events[2] == ("send_attachment", "alice", str(png), True)
        assert backend.events[3] == ("send", "alice", "caption text")

        assert len(staged_items(app)) == 0
        assert composer.value == ""
        assert "sent" in static_text(app, "#status").casefold()


async def test_send_attachments_only_no_text(tmp_path: Path) -> None:
    """Enter with staged items and no text sends attachments, no backend.send."""
    backend = RecordingBackend()
    app = make_app(backend)
    f1 = tmp_path / "one.png"
    f1.write_bytes(PNG_BYTES)
    f2 = tmp_path / "two.jpg"
    f2.write_bytes(JPEG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        await _stage_files(app, pilot, [f1, f2])
        composer = app.query_one("#composer", Input)
        composer.focus()
        assert composer.value == ""
        await settle(pilot)

        await pilot.press("enter")
        await wait_until(pilot, lambda: not app._composer_state.sending and not app._composer_state.transferring)
        await settle(pilot)

        assert len(backend.events) == 2
        assert backend.events[0] == ("send_attachment", "alice", str(f1), True)
        assert backend.events[1] == ("send_attachment", "alice", str(f2), True)
        assert not any(e[0] == "send" for e in backend.events)
        assert len(staged_items(app)) == 0


async def test_send_reply_with_staged_attachments(tmp_path: Path) -> None:
    """Reply + staged attachments: attachments via send_attachment, text via reply."""
    backend = RecordingBackend()
    app = make_app(backend)
    f1 = tmp_path / "r1.png"
    f1.write_bytes(PNG_BYTES)
    f2 = tmp_path / "r2.txt"
    f2.write_text("reply doc", encoding="utf-8")

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)

        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)
        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id is not None)
        await settle(pilot)
        await pilot.press("r")
        await wait_until(pilot, lambda: app._composer_state.reply_target is not None)
        await settle(pilot)
        target_msg_id = app._composer_state.reply_target[1]

        await _stage_files(app, pilot, [f1, f2])
        composer = app.query_one("#composer", Input)
        composer.focus()
        composer.value = "reply body"
        await settle(pilot)

        await pilot.press("enter")
        await wait_until(pilot, lambda: not app._composer_state.sending and not app._composer_state.transferring)
        await settle(pilot)

        assert len(backend.events) == 3
        assert backend.events[0] == ("send_attachment", "alice", str(f1), True)
        assert backend.events[1] == ("send_attachment", "alice", str(f2), False)
        assert backend.events[2] == ("reply", "alice", target_msg_id, "reply body")

        assert app._composer_state.reply_target is None
        assert composer.value == ""
        assert len(staged_items(app)) == 0


# ---------------------------------------------------------------------------
# 4. Failure in the middle & unconfirmed result
# ---------------------------------------------------------------------------


async def test_confirmed_failure_mid_send_stops_keeps_remaining(tmp_path: Path) -> None:
    """Confirmed error on item 2: stops; item 1 removed; items 2,3 + text kept."""
    backend = FailOnNthAttachmentBackend(2, RuntimeError("rejected"))
    app = make_app(backend)
    files = []
    for i in range(3):
        f = tmp_path / f"fail_{i}.png"
        f.write_bytes(PNG_BYTES)
        files.append(f)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        await _stage_files(app, pilot, files)
        composer = app.query_one("#composer", Input)
        composer.focus()
        composer.value = "after"
        await settle(pilot)

        await pilot.press("enter")
        await wait_until(pilot, lambda: not app._composer_state.sending and not app._composer_state.transferring)
        await settle(pilot)

        assert len(backend.attachment_calls) == 2
        assert backend.send_calls == []

        remaining = staged_items(app)
        assert len(remaining) == 2
        assert [i.path for i in remaining] == [files[1], files[2]]

        assert composer.value == "after"

        status = static_text(app, "#status")
        assert "rejected" in status
        assert "failed" in status.casefold()

        assert all(f.exists() for f in files)


async def test_confirmed_failure_with_protocol_error(tmp_path: Path) -> None:
    """ProtocolError with response_error=True is a confirmed failure."""
    error = ProtocolError("rejected", response_error=True, unconfirmed=False)
    backend = FailOnNthAttachmentBackend(2, error)
    app = make_app(backend)
    files = []
    for i in range(3):
        f = tmp_path / f"proto_{i}.png"
        f.write_bytes(PNG_BYTES)
        files.append(f)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        await _stage_files(app, pilot, files)
        composer = app.query_one("#composer", Input)
        composer.focus()
        composer.value = "after"
        await settle(pilot)

        await pilot.press("enter")
        await wait_until(pilot, lambda: not app._composer_state.sending and not app._composer_state.transferring)
        await settle(pilot)

        assert len(backend.attachment_calls) == 2
        assert backend.send_calls == []
        remaining = staged_items(app)
        assert len(remaining) == 2
        assert [i.path for i in remaining] == [files[1], files[2]]
        assert composer.value == "after"
        status = static_text(app, "#status")
        assert "unconfirmed" not in status.casefold()


async def test_unconfirmed_failure_mid_send_removes_item_warns(tmp_path: Path) -> None:
    """Unconfirmed error on item 2: item 2 removed, warning shown, item 3 stays."""
    error = ProtocolError("timed out", unconfirmed=True, timed_out=True)
    backend = FailOnNthAttachmentBackend(2, error)
    app = make_app(backend)
    files = []
    for i in range(3):
        f = tmp_path / f"unc_{i}.png"
        f.write_bytes(PNG_BYTES)
        files.append(f)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        await _stage_files(app, pilot, files)
        composer = app.query_one("#composer", Input)
        composer.focus()
        composer.value = "after"
        await settle(pilot)

        await pilot.press("enter")
        await wait_until(pilot, lambda: not app._composer_state.sending and not app._composer_state.transferring)
        await settle(pilot)

        assert len(backend.attachment_calls) == 2
        assert backend.send_calls == []

        remaining = staged_items(app)
        assert len(remaining) == 1
        assert remaining[0].path == files[2]

        assert composer.value == "after"

        status = static_text(app, "#status")
        assert "unconfirmed" in status.casefold()


async def test_unconfirmed_failure_deletes_temp_file(tmp_path: Path) -> None:
    """Unconfirmed failure on a temp item removes it and deletes its temp file."""
    error = ProtocolError("timed out", unconfirmed=True, timed_out=True)

    class FailFirstBackend(DemoBackend):
        def __init__(self):
            super().__init__()
            self.calls = 0

        async def send_attachment(self, thread_id, path, *, image):
            self.calls += 1
            if self.calls == 1:
                raise error
            await super().send_attachment(thread_id, path, image=image)

    responses = _image_only_responses(PNG_BYTES, "image/png")
    runner, _ = _make_runner(responses)
    backend = FailFirstBackend()
    app = make_app(
        backend,
        clipboard_runner=runner,
        clipboard_environ=WAYLAND_ENV,
        clipboard_which=_wayland_which,
    )

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.focus()
        await settle(pilot)

        await pilot.press("ctrl+v")
        await wait_until(pilot, lambda: len(staged_items(app)) == 1)
        await settle(pilot)

        item = staged_items(app)[0]
        temp_path = item.path
        assert temp_path.exists()

        await pilot.press("enter")
        await wait_until(pilot, lambda: not app._composer_state.sending and not app._composer_state.transferring)
        await settle(pilot)

        assert len(staged_items(app)) == 0
        assert not temp_path.exists()
        assert "unconfirmed" in static_text(app, "#status").casefold()


# ---------------------------------------------------------------------------
# 5. Chat switch & isolation
# ---------------------------------------------------------------------------


async def test_chat_switch_isolates_staging(tmp_path: Path) -> None:
    """Staged items in chat A stay in A; switching to B hides them; back restores."""
    backend = RecordingBackend()
    app = make_app(backend)
    file_a = tmp_path / "chat_a_file.png"
    file_a.write_bytes(PNG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        await _stage_files(app, pilot, [file_a])
        assert len(staged_items(app, "alice")) == 1
        assert staging_strip(app).has_class("visible")

        await open_chat(app, pilot, "bob")
        assert app._selected_id == "bob"
        assert not staging_strip(app).has_class("visible")
        assert len(staged_items(app, "bob")) == 0
        assert len(staged_items(app, "alice")) == 1

        composer = app.query_one("#composer", Input)
        composer.focus()
        composer.value = "hello bob"
        await settle(pilot)
        await pilot.press("enter")
        await wait_until(pilot, lambda: not app._composer_state.sending and not app._composer_state.transferring)
        await settle(pilot)

        assert len(backend.events) == 1
        assert backend.events[0] == ("send", "bob", "hello bob")

        assert len(staged_items(app, "alice")) == 1

        await open_chat(app, pilot, "alice")
        assert app._selected_id == "alice"
        assert len(staged_items(app, "alice")) == 1
        assert staging_strip(app).has_class("visible")


# ---------------------------------------------------------------------------
# 6. Double Enter protection
# ---------------------------------------------------------------------------


async def test_double_enter_does_not_duplicate_sends(tmp_path: Path) -> None:
    """Pressing Enter twice while a send is blocked sends each item once."""
    backend = BlockingSendBackend()
    app = make_app(backend)
    f1 = tmp_path / "dbl_1.png"
    f1.write_bytes(PNG_BYTES)
    f2 = tmp_path / "dbl_2.png"
    f2.write_bytes(PNG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        await _stage_files(app, pilot, [f1, f2])
        composer = app.query_one("#composer", Input)
        composer.focus()
        composer.value = "caption"
        await settle(pilot)

        # First send starts and blocks on item 1.
        send_task = asyncio.create_task(app._controllers.send._send_current())
        await asyncio.wait_for(backend.send_started.wait(), timeout=3.0)
        await settle(pilot)
        assert app._composer_state.sending or app._composer_state.transferring
        assert len(backend.attachment_calls) == 1

        # Second send attempt while blocked: must be rejected.
        await app._controllers.send._send_current()
        status = static_text(app, "#status")
        assert "already in progress" in status
        assert len(backend.attachment_calls) == 1

        # Third attempt also rejected.
        await app._controllers.send._send_current()
        assert len(backend.attachment_calls) == 1

        # Release the block; the first send completes all items.
        backend.send_release.set()
        await asyncio.wait_for(send_task, timeout=5.0)
        await wait_until(
            pilot, lambda: not app._composer_state.sending and not app._composer_state.transferring
        )
        await settle(pilot)

        attachment_paths = [c[1] for c in backend.attachment_calls]
        assert attachment_paths == [str(f1), str(f2)]
        assert len(attachment_paths) == len(set(attachment_paths))


# ---------------------------------------------------------------------------
# 7. Temp file cleanup & real file safety
# ---------------------------------------------------------------------------


async def test_temp_file_deleted_after_successful_send(tmp_path: Path) -> None:
    """Pasted clipboard image temp file is deleted after successful send."""
    responses = _image_only_responses(PNG_BYTES, "image/png")
    runner, _ = _make_runner(responses)
    backend = RecordingBackend()
    app = make_app(
        backend,
        clipboard_runner=runner,
        clipboard_environ=WAYLAND_ENV,
        clipboard_which=_wayland_which,
    )

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.focus()
        await settle(pilot)

        await pilot.press("ctrl+v")
        await wait_until(pilot, lambda: len(staged_items(app)) == 1)
        await settle(pilot)

        item = staged_items(app)[0]
        temp_path = item.path
        assert temp_path.exists()

        await pilot.press("enter")
        await wait_until(pilot, lambda: not app._composer_state.sending and not app._composer_state.transferring)
        await settle(pilot)

        assert not temp_path.exists()
        assert len(staged_items(app)) == 0
        assert len(backend.events) == 1
        assert backend.events[0][0] == "send_attachment"


async def test_temp_files_deleted_on_app_quit(tmp_path: Path) -> None:
    """Exiting run_test (on_unmount) cleans up remaining temp files."""
    responses = _image_only_responses(PNG_BYTES, "image/png")
    runner, _ = _make_runner(responses)
    backend = RecordingBackend()
    app = make_app(
        backend,
        clipboard_runner=runner,
        clipboard_environ=WAYLAND_ENV,
        clipboard_which=_wayland_which,
    )

    temp_paths: list[Path] = []
    temp_dir: Path | None = None
    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.focus()
        await settle(pilot)

        await pilot.press("ctrl+v")
        await wait_until(pilot, lambda: len(staged_items(app)) == 1)
        await pilot.press("ctrl+v")
        await wait_until(pilot, lambda: len(staged_items(app)) == 2)
        await settle(pilot)

        temp_paths = [i.path for i in staged_items(app)]
        assert all(p.exists() for p in temp_paths)
        temp_dir = temp_paths[0].parent
        assert temp_dir.exists()

    assert all(not p.exists() for p in temp_paths)
    assert temp_dir is not None and not temp_dir.exists()


async def test_real_files_never_deleted_on_send_remove_clear_quit(
    tmp_path: Path,
) -> None:
    """Real user files survive send, remove, clear, and quit."""
    backend = RecordingBackend()
    app = make_app(backend)
    real_files = []
    for name in ("real_a.png", "real_b.jpg", "real_c.txt"):
        f = tmp_path / name
        if name.endswith(".png"):
            f.write_bytes(PNG_BYTES)
        elif name.endswith(".jpg"):
            f.write_bytes(JPEG_BYTES)
        else:
            f.write_text("real content", encoding="utf-8")
        real_files.append(f)
    original_bytes = {f: f.read_bytes() for f in real_files}

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)

        await _stage_files(app, pilot, real_files)
        assert len(staged_items(app)) == 3
        strip = staging_strip(app)
        middle_id = staged_items(app)[1].item_id
        button = {b.item_id: b for b in strip.query(StagedRemoveButton)}[middle_id]
        await pilot.click(button)
        await settle(pilot)
        assert len(staged_items(app)) == 2
        assert all(f.exists() for f in real_files)

        await _stage_files(app, pilot, [real_files[1]])
        assert len(staged_items(app)) == 3
        composer = app.query_one("#composer", Input)
        composer.focus()
        await pilot.press("escape")
        await settle(pilot)
        assert len(staged_items(app)) == 0
        assert all(f.exists() for f in real_files)

        await _stage_files(app, pilot, real_files[:2])
        await pilot.press("enter")
        await wait_until(pilot, lambda: not app._composer_state.sending and not app._composer_state.transferring)
        await settle(pilot)
        assert all(f.exists() for f in real_files)

        await _stage_files(app, pilot, [real_files[2]])
        assert len(staged_items(app)) == 1

    for f in real_files:
        assert f.exists()
        assert f.read_bytes() == original_bytes[f]


async def test_real_files_survive_backspace_removal(tmp_path: Path) -> None:
    """Backspace-on-empty removing real files never deletes them."""
    backend = RecordingBackend()
    app = make_app(backend)
    f1 = tmp_path / "keep_1.png"
    f1.write_bytes(PNG_BYTES)
    f2 = tmp_path / "keep_2.png"
    f2.write_bytes(PNG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        await _stage_files(app, pilot, [f1, f2])
        composer = app.query_one("#composer", Input)
        composer.focus()
        assert composer.value == ""
        await settle(pilot)

        await pilot.press("backspace")
        await settle(pilot)
        assert len(staged_items(app)) == 1
        assert f1.exists() and f2.exists()

        await pilot.press("backspace")
        await settle(pilot)
        assert len(staged_items(app)) == 0
        assert f1.exists() and f2.exists()


# ---------------------------------------------------------------------------
# 8. Plain text unchanged, sentence with path, relative path
# ---------------------------------------------------------------------------


async def test_paste_plain_text_inserted_verbatim_not_staged(tmp_path: Path) -> None:
    """Paste('just plain hello') inserts text exactly once; nothing staged."""
    backend = RecordingBackend()
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)

        await _paste_text(app, pilot, "just plain hello")

        assert composer.value == "just plain hello"
        assert len(staged_items(app)) == 0
        assert not staging_strip(app).has_class("visible")


async def test_paste_sentence_with_path_stays_text(tmp_path: Path) -> None:
    """Paste('please check <file> later') inserts as text; nothing staged."""
    backend = RecordingBackend()
    app = make_app(backend)
    real = tmp_path / "report.png"
    real.write_bytes(PNG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)

        text = f"please check {real} later"
        await _paste_text(app, pilot, text)

        assert composer.value == text
        assert len(staged_items(app)) == 0


async def test_paste_relative_path_stays_text(tmp_path: Path, monkeypatch) -> None:
    """Paste('relative.txt') even when it exists in cwd stays text."""
    backend = RecordingBackend()
    app = make_app(backend)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "relative.txt").write_text("x", encoding="utf-8")

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)

        await _paste_text(app, pilot, "relative.txt")
        assert composer.value == "relative.txt"
        assert len(staged_items(app)) == 0

        composer.value = ""
        await settle(pilot)
        await _paste_text(app, pilot, "./relative.txt")
        assert composer.value == "./relative.txt"
        assert len(staged_items(app)) == 0


async def test_paste_nonexistent_absolute_path_stays_text(tmp_path: Path) -> None:
    """Paste('/nonexistent/file.png') stays text; nothing staged."""
    backend = RecordingBackend()
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)

        await _paste_text(app, pilot, "/nonexistent/file.png")
        assert composer.value == "/nonexistent/file.png"
        assert len(staged_items(app)) == 0


async def test_paste_mixed_valid_and_invalid_stays_text(tmp_path: Path) -> None:
    """Paste with one valid + one invalid path: all-or-nothing, stays text.

    The composer is a single-line Input, so the lines are joined with one
    space instead of silently dropping every line but the first.
    """
    backend = RecordingBackend()
    app = make_app(backend)
    good = tmp_path / "good.png"
    good.write_bytes(PNG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)

        text = f"{good}\n/nonexistent/other.png"
        await _paste_text(app, pilot, text)
        assert len(staged_items(app)) == 0
        assert composer.value == f"{good} /nonexistent/other.png"


# ---------------------------------------------------------------------------
# 9. Layout checks
# ---------------------------------------------------------------------------


async def test_staging_strip_hidden_when_empty(tmp_path: Path) -> None:
    """With nothing staged, #staging-strip has display:none."""
    backend = RecordingBackend()
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        strip = staging_strip(app)
        assert not strip.has_class("visible")
        assert strip.styles.display == "none"


async def test_compact_mode_small_window(tmp_path: Path) -> None:
    """Small window (18 rows, at compact threshold): strip compact, conversation visible."""
    backend = RecordingBackend()
    app = make_app(backend)
    img = tmp_path / "compact.png"
    img.write_bytes(PNG_BYTES)

    async with app.run_test(size=(80, 18)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        await _stage_files(app, pilot, [img])
        await settle(pilot)

        strip = staging_strip(app)
        assert strip.has_class("visible")
        assert strip.has_class("compact")

        view = app.query_one("#conversation", ConversationView)
        assert view.size.height > 0 or view.content_region.height > 0

        composer = app.query_one("#composer", Input)
        assert composer.styles.display != "none"
        assert app._selected_id == "alice"


async def test_fourteen_row_layout_with_staged_image(tmp_path: Path) -> None:
    """14-row windows (80x14 and 60x14): staging keeps conversation visible.

    With the has-staged/short CSS fix, the compact staging strip takes
    exactly 1 row and the composer keeps its 3-row region, so the
    conversation view retains a positive height.
    """
    img = tmp_path / "fourteen.png"
    img.write_bytes(PNG_BYTES)

    for width in (80, 60):
        backend = RecordingBackend()
        app = make_app(backend)
        async with app.run_test(size=(width, 14)) as pilot:
            await settle(pilot)
            await open_alice(app, pilot)

            view = app.query_one("#conversation", ConversationView)
            strip = staging_strip(app)
            composer = app.query_one("#composer", Input)

            # Baseline: nothing staged.
            assert not strip.has_class("visible")
            height_before = view.region.height

            # Stage an image.
            await _stage_files(app, pilot, [img])
            await settle(pilot)

            assert strip.has_class("visible")
            assert strip.has_class("compact")
            assert strip.region.height == 1
            assert view.region.height > 0
            assert view.region.height >= height_before or view.region.height >= 3
            assert composer.region.height == 3


async def test_narrow_terminal_multiple_items(tmp_path: Path) -> None:
    """60-column terminal: staging multiple items fits without crashing."""
    backend = RecordingBackend()
    app = make_app(backend)
    files = []
    for i in range(4):
        f = tmp_path / f"narrow_file_number_{i}.png"
        f.write_bytes(PNG_BYTES)
        files.append(f)

    async with app.run_test(size=(60, 24)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        await _stage_files(app, pilot, files)
        await settle(pilot)

        assert len(staged_items(app)) == 4
        strip = staging_strip(app)
        assert strip.has_class("visible")
        assert app.screen.has_class("narrow")

        composer = app.query_one("#composer", Input)
        composer.focus()
        composer.value = "narrow draft"
        await settle(pilot)
        assert composer.value == "narrow draft"

        await pilot.press("enter")
        await wait_until(pilot, lambda: not app._composer_state.sending and not app._composer_state.transferring)
        await settle(pilot)
        assert len(backend.events) == 5


async def test_staging_preserves_bottom_pin(tmp_path: Path) -> None:
    """With conversation pinned to bottom, staging keeps it pinned."""
    backend = RecordingBackend()
    await backend.start()
    for i in range(30):
        await backend.send("alice", f"seeded message number {i}")
    app = make_app(backend)
    img = tmp_path / "pinned.png"
    img.write_bytes(PNG_BYTES)

    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        view = app.query_one("#conversation", ConversationView)
        await settle(pilot)

        await wait_until(
            pilot,
            lambda: view.is_pinned or view.scroll_offset.y >= view.max_scroll_y - 1,
        )

        await _stage_files(app, pilot, [img])
        await settle(pilot)
        await settle(pilot, 6)

        assert view.is_pinned or view.scroll_offset.y >= view.max_scroll_y - 1


async def test_staging_strip_visible_class_toggles(tmp_path: Path) -> None:
    """Strip gains 'visible' on stage, loses it when emptied."""
    backend = RecordingBackend()
    app = make_app(backend)
    f1 = tmp_path / "toggle.png"
    f1.write_bytes(PNG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        strip = staging_strip(app)
        assert not strip.has_class("visible")

        await _stage_files(app, pilot, [f1])
        assert strip.has_class("visible")

        composer = app.query_one("#composer", Input)
        composer.focus()
        composer.value = ""
        await settle(pilot)
        await pilot.press("backspace")
        await settle(pilot)
        assert not strip.has_class("visible")


# ---------------------------------------------------------------------------
# Extra: webp staged as non-image send but with thumbnail
# ---------------------------------------------------------------------------


async def test_webp_staged_as_document_with_thumbnail(tmp_path: Path) -> None:
    """WebP has thumbnail (previewable) but send_as_image=False (not F3 type)."""
    backend = RecordingBackend()
    app = make_app(backend)
    webp = tmp_path / "anim.webp"
    webp.write_bytes(WEBP_BYTES)
    txt = tmp_path / "doc.txt"
    txt.write_text("plain", encoding="utf-8")

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        await _stage_files(app, pilot, [webp, txt])
        await settle(pilot)

        items = staged_items(app)
        assert len(items) == 2
        assert items[0].has_thumbnail is True
        assert items[0].send_as_image is False
        assert items[1].has_thumbnail is False
        assert items[1].send_as_image is False

        composer = app.query_one("#composer", Input)
        composer.focus()
        await settle(pilot)
        await pilot.press("enter")
        await wait_until(pilot, lambda: not app._composer_state.sending and not app._composer_state.transferring)
        await settle(pilot)

        assert backend.events[0] == ("send_attachment", "alice", str(webp), False)
        assert backend.events[1] == ("send_attachment", "alice", str(txt), False)
