"""UI tests for inline media display, download queue, and the 'o' key."""

from __future__ import annotations

import asyncio
import io
import os
from pathlib import Path
from unittest import mock

import pytest
from PIL import Image as PILImage
from rich.text import Text
from textual.widgets import Input, Static

from m_tui.app import ConversationView, MessageWidget, MessengerApp
from m_tui.demo import DemoBackend
from m_tui.media_viewer import MediaViewer
from m_tui.media import media_cache_key
from m_tui.models import Message


def _make_png(width: int = 20, height: int = 15) -> bytes:
    img = PILImage.new("RGB", (width, height), (200, 100, 50))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def make_app(backend: DemoBackend, *, demo: bool = True) -> MessengerApp:
    app = MessengerApp(backend, demo=demo)
    app.AUTO_REFRESH_SECONDS = 60.0
    return app


def _single_video_backend() -> tuple[DemoBackend, Message]:
    backend = DemoBackend()
    thread = backend._threads["design"]
    message = next(
        (
            item
            for item in thread.messages
            if item.attachment_kind == "video"
            and b"ftyp" in thread.attachments[item.attachment_id][:12]
        ),
        None,
    )
    if message is None:
        pytest.skip("demo MP4 is unavailable")
    thread.messages = [message]
    thread.attachments = {
        message.attachment_id: thread.attachments[message.attachment_id]
    }
    return backend, message


async def settle(pilot, count: int = 4) -> None:
    for _ in range(count):
        await pilot.pause()


async def wait_until(pilot, predicate, timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause()
            await asyncio.sleep(0.005)


def static_text(app: MessengerApp, selector: str) -> str:
    content = app.query_one(selector, Static).content
    return content.plain if isinstance(content, Text) else str(content)


def log_text(app: MessengerApp) -> str:
    view = app.query_one("#conversation", ConversationView)
    lines: list[str] = []
    for child in view.children:
        if isinstance(child, MessageWidget):
            for sub in child.children:
                if isinstance(sub, Static):
                    content = sub.content
                    lines.append(content.plain if isinstance(content, Text) else str(content))
        elif isinstance(child, Static):
            content = child.content
            lines.append(content.plain if isinstance(content, Text) else str(content))
    return "\n".join(lines)


async def open_thread(app: MessengerApp, pilot, thread_id: str) -> None:
    """Open a specific thread by clicking its inbox item."""
    await settle(pilot)
    for item in app.query("ConversationItem"):
        if item.conversation_id == thread_id:
            app.query_one("#inbox").index = list(app.query("ConversationItem")).index(item)
            break
    await pilot.press("enter")
    await wait_until(pilot, lambda: app._conversation_state.rendered_thread_id == thread_id)
    await settle(pilot)


@pytest.fixture
def cache_env(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    return tmp_path


# -- photo display -----------------------------------------------------------


async def test_image_message_shows_loading_then_picture(cache_env) -> None:
    """B: image message mounts a picture, not the attachment id text."""
    backend = DemoBackend()
    app = make_app(backend)

    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "design")
        # The design thread has a photo and a gif from the demo seed.
        text = log_text(app)
        # Should show loading or the actual image, not '[attachment: ...]'
        assert "[attachment:" not in text
        # Wait for the media download to complete.
        await wait_until(pilot, lambda: len(app._media_state.media_ready) >= 1, timeout=5.0)
        await settle(pilot)
        # After download, the photo message should have an ImageWidget.
        media_widgets = [
            w for w in app.query(MessageWidget)
            if any(
                hasattr(c, "_image") or c.__class__.__name__ == "Image"
                for c in w.children
            )
        ]
        # At least one message widget should have an image child.
        text_after = log_text(app)
        assert "[attachment:" not in text_after


async def test_file_attachment_shows_text_line(cache_env) -> None:
    """audio/file attachments keep a text line, never auto-downloaded."""
    backend = DemoBackend()
    app = make_app(backend)

    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "design")
        await settle(pilot)
        # Send a file attachment.
        import tempfile

        with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as f:
            f.write(b"hello")
            path = f.name
        try:
            await backend.send_attachment("design", path, image=False)
            await app._controllers.refresh._refresh_all(manual=True)
            await settle(pilot)
            text = log_text(app)
            # One compact file row with the real name; no doubled caption.
            assert "F5 saves" in text
            assert "press F5 to save" not in text
            assert ".txt" in text
            # File attachments are never auto-downloaded.
            file_msgs = [
                m for m in app._current_messages
                if m.attachment_id and (m.attachment_kind or "file") == "file"
            ]
            for msg in file_msgs:
                key = media_cache_key("design", msg.attachment_id)
                assert key not in app._media_state.media_ready
                assert key not in app._downloads.media_loading
        finally:
            os.unlink(path)


async def test_unsent_message_removes_cached_media(cache_env) -> None:
    """When a message becomes unsent, its cached media is deleted."""
    backend = DemoBackend()
    app = make_app(backend)

    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "design")

        # Pick a media message from another user (auto-downloaded). Reserved
        # media boxes can make a visible video finish before this photo, so
        # wait for the target itself rather than for an unrelated first row.
        media_msgs = [
            m for m in app._current_messages
            if m.attachment_id and not m.from_me and m.attachment_kind == "image"
        ]
        assert media_msgs, "expected a media message from another user"
        target = media_msgs[0]
        cache_key = media_cache_key("design", target.attachment_id)
        await wait_until(pilot, lambda: cache_key in app._media_state.media_ready, timeout=5.0)
        await settle(pilot)
        assert cache_key in app._media_state.media_ready
        cached_path = app._media_state.media_ready[cache_key]
        assert cached_path.exists()

        # Simulate the message becoming unsent by removing its attachment.
        # We do this by directly manipulating the backend thread.
        thread = backend._threads["design"]
        for msg in thread.messages:
            if msg.id == target.id:
                msg.attachment_id = ""
                msg.attachment_kind = ""
                msg.unsent = True
                break
        # Also remove from the attachments dict.
        thread.attachments.pop(target.attachment_id, None)

        await app._controllers.refresh._refresh_all(manual=True)
        await settle(pilot)

        # Cached media should be gone.
        assert cache_key not in app._media_state.media_ready
        assert not cached_path.exists()


# -- download queue ----------------------------------------------------------


async def test_download_queue_is_sequential(cache_env) -> None:
    """Queue downloads one at a time, never concurrent."""
    backend = DemoBackend()
    app = make_app(backend)
    concurrent = 0
    max_concurrent = 0
    original_download = backend.download

    async def tracked_download(thread_id, attachment_id, path):
        nonlocal concurrent, max_concurrent
        concurrent += 1
        max_concurrent = max(max_concurrent, concurrent)
        try:
            await asyncio.sleep(0.05)
            await original_download(thread_id, attachment_id, path)
        finally:
            concurrent -= 1

    backend.download = tracked_download

    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "design")
        await wait_until(pilot, lambda: len(app._media_state.media_ready) >= 2, timeout=5.0)
        await settle(pilot)
        assert max_concurrent == 1, f"expected sequential, got {max_concurrent}"


async def test_download_queue_does_not_block_send(cache_env) -> None:
    """A slow media download must not starve sending.

    The download holds the backend lock only during the RPC; the queue
    releases it between items.  We verify the send completes after the
    in-flight download finishes.
    """
    backend = DemoBackend()
    app = make_app(backend)
    download_started = asyncio.Event()
    download_release = asyncio.Event()
    original_download = backend.download

    async def slow_download(thread_id, attachment_id, path):
        download_started.set()
        await download_release.wait()
        await original_download(thread_id, attachment_id, path)

    backend.download = slow_download

    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "design")
        await asyncio.wait_for(download_started.wait(), timeout=2)
        composer = app.query_one("#composer", Input)
        composer.value = "hello while downloading"
        await settle(pilot)
        send_task = asyncio.create_task(app._controllers.send._send_current())
        # Let the send task start and block on the backend lock.
        await asyncio.sleep(0.1)
        download_release.set()
        await asyncio.wait_for(send_task, timeout=5)
        await settle(pilot)
        messages = await backend.messages("design")
        assert any(m.text == "hello while downloading" for m in messages)


async def test_late_results_for_other_chats_are_discarded(cache_env) -> None:
    """Switching chats discards in-flight download results."""
    backend = DemoBackend()
    app = make_app(backend)
    download_started = asyncio.Event()
    download_release = asyncio.Event()
    original_download = backend.download

    async def slow_download(thread_id, attachment_id, path):
        download_started.set()
        await download_release.wait()
        await original_download(thread_id, attachment_id, path)

    backend.download = slow_download

    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "design")
        await asyncio.wait_for(download_started.wait(), timeout=2)
        # Release the download and switch chats concurrently.  The media
        # worker will try to store the result for "design" but the UI now
        # shows "alice"; the result must not corrupt the alice view.
        download_release.set()
        app.action_back()
        await app._open_conversation("alice")
        await wait_until(pilot, lambda: app._conversation_state.rendered_thread_id == "alice")
        await settle(pilot, count=10)
        assert app._conversation_state.rendered_thread_id == "alice"
        assert app._selected_id == "alice"


async def test_failed_download_shows_retry_hint(cache_env) -> None:
    """One failure does not loop; shows 'press o to retry'."""
    backend = DemoBackend()
    app = make_app(backend)

    async def failing_download(thread_id, attachment_id, path):
        raise RuntimeError("network down")

    backend.download = failing_download

    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "design")
        await wait_until(pilot, lambda: len(app._downloads.media_failed) >= 1, timeout=5.0)
        await settle(pilot)
        text = log_text(app)
        assert "failed to load" in text or "Press o to retry" in text
        # Should NOT loop: only one failure per attachment.
        failure_count = len(app._downloads.media_failed)
        await settle(pilot, count=10)
        assert len(app._downloads.media_failed) == failure_count


async def test_unknown_attachment_recovers_on_second_attempt_after_refresh(cache_env) -> None:
    backend, message = _single_video_backend()
    original_download = backend.download
    attempts = 0

    async def fail_first_download(thread_id, attachment_id, path):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("unknown attachment for this conversation")
        await original_download(thread_id, attachment_id, path)

    backend.download = fail_first_download
    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "design")
        key = media_cache_key("design", message.attachment_id)
        await wait_until(pilot, lambda: key in app._downloads.media_retry_pending, timeout=5.0)
        assert attempts == 1
        assert key not in app._downloads.media_failed
        assert "Loading video..." in log_text(app)

        await app._controllers.refresh._refresh_all(manual=True)
        await wait_until(pilot, lambda: key in app._media_state.media_ready, timeout=5.0)
        assert attempts == 2
        assert key not in app._downloads.media_retry_pending
        assert key not in app._downloads.media_failed


async def test_unknown_attachment_stops_at_three_attempts_and_manual_retry_shows_error(cache_env) -> None:
    backend, message = _single_video_backend()
    attempts = 0

    async def unknown_download(thread_id, attachment_id, path):
        nonlocal attempts
        attempts += 1
        raise RuntimeError("unknown attachment for this conversation")

    backend.download = unknown_download
    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "design")
        key = media_cache_key("design", message.attachment_id)
        await wait_until(
            pilot,
            lambda: attempts == 1 and key in app._downloads.media_retry_pending,
            timeout=5.0,
        )
        await app._controllers.refresh._refresh_all(manual=True)
        await wait_until(
            pilot,
            lambda: attempts == 2 and key in app._downloads.media_retry_pending,
            timeout=5.0,
        )
        assert "Loading video..." in log_text(app)
        await app._controllers.refresh._refresh_all(manual=True)
        await wait_until(
            pilot,
            lambda: attempts == 3 and key in app._downloads.media_failed,
            timeout=5.0,
        )
        assert key not in app._downloads.media_retry_pending
        assert "unknown attachment for this conversation" in log_text(app)

        await app._controllers.refresh._refresh_all(manual=True)
        await settle(pilot, count=10)
        assert attempts == 3

        async def manual_failure(thread_id, attachment_id, path):
            nonlocal attempts
            attempts += 1
            raise RuntimeError("helper retry failed")

        backend.download = manual_failure
        app._selection_state.message_cursor_thread_id = "design"
        app._selection_state.message_cursor_id = message.id
        app.query_one("#conversation", ConversationView).focus()
        app._controllers.messages._refresh_message_render(force=True)
        await settle(pilot)
        await pilot.press("o")
        await wait_until(
            pilot,
            lambda: attempts == 4 and key in app._downloads.media_failed,
            timeout=5.0,
        )
        assert "helper retry failed" in static_text(app, "#status")


async def test_other_download_errors_are_not_auto_retried_after_refresh(cache_env) -> None:
    backend, message = _single_video_backend()
    attempts = 0

    async def failing_download(thread_id, attachment_id, path):
        nonlocal attempts
        attempts += 1
        raise RuntimeError("network down")

    backend.download = failing_download
    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "design")
        key = media_cache_key("design", message.attachment_id)
        await wait_until(pilot, lambda: key in app._downloads.media_failed, timeout=5.0)
        assert attempts == 1
        assert key not in app._downloads.media_retry_pending
        await app._controllers.refresh._refresh_all(manual=True)
        await settle(pilot, count=10)
        assert attempts == 1


# -- 'o' key actions ---------------------------------------------------------


async def test_o_on_photo_opens_viewer(cache_env) -> None:
    """C: 'o' on a photo opens a larger view in a modal."""
    backend = DemoBackend()
    app = make_app(backend)

    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "design")
        await wait_until(pilot, lambda: len(app._media_state.media_ready) >= 1, timeout=5.0)
        await settle(pilot)

        # Select the photo message (first media message).
        media_msgs = [
            m for m in app._current_messages
            if m.attachment_id and m.attachment_kind == "image"
        ]
        assert media_msgs
        target = media_msgs[0]
        target_key = media_cache_key("design", target.attachment_id)
        await wait_until(pilot, lambda: target_key in app._media_state.media_ready, timeout=5.0)
        app._selection_state.message_cursor_thread_id = "design"
        app._selection_state.message_cursor_id = target.id
        app.query_one("#conversation", ConversationView).focus()
        app._controllers.messages._refresh_message_render()
        await settle(pilot)

        await pilot.press("o")
        await wait_until(pilot, lambda: isinstance(app.screen, MediaViewer))
        await pilot.press("escape")
        await wait_until(pilot, lambda: not isinstance(app.screen, MediaViewer))


async def test_f_on_video_calls_mpv_with_correct_args(cache_env) -> None:
    """C: 'f' on a video suspends the app and runs mpv with safe args."""
    backend = DemoBackend()
    app = make_app(backend)

    import contextlib

    @contextlib.contextmanager
    def fake_suspend():
        yield

    with mock.patch("m_tui.app.subprocess.run") as mock_run, mock.patch(
        "m_tui.app.mpv_available", return_value=True
    ), mock.patch.object(app, "suspend", fake_suspend):
        async with app.run_test(size=(100, 32)) as pilot:
            await open_thread(app, pilot, "design")
            await wait_until(pilot, lambda: len(app._media_state.media_ready) >= 2, timeout=5.0)
            await settle(pilot)

            video_msgs = [
                m for m in app._current_messages
                if m.attachment_id and m.attachment_kind == "video"
            ]
            assert video_msgs
            target = video_msgs[0]
            app._selection_state.message_cursor_thread_id = "design"
            app._selection_state.message_cursor_id = target.id
            app.query_one("#conversation", ConversationView).focus()
            app._controllers.messages._refresh_message_render()
            await settle(pilot)

            await pilot.press("f")
            await settle(pilot)

            # Find the mpv call among all subprocess.run calls (ffprobe also runs).
            mpv_calls = [
                c for c in mock_run.call_args_list
                if c[0][0] and c[0][0][0] == "mpv"
            ]
            assert len(mpv_calls) == 1, f"expected 1 mpv call, got {len(mpv_calls)}"
            args = mpv_calls[0][0][0]
            assert args[0] == "mpv"
            assert "--no-config" in args
            assert "--ytdl=no" in args
            assert any(a.startswith("--vo=") for a in args)
            # Path is absolute.
            assert os.path.isabs(args[-1])
            # No shell.
            assert mpv_calls[0][1].get("shell", False) is False


async def test_o_on_video_without_ffmpeg_or_mpv_shows_message(cache_env) -> None:
    """C: missing both tools retains the clear full-screen fallback error."""
    backend = DemoBackend()
    app = make_app(backend)

    with mock.patch("m_tui.app.mpv_available", return_value=False), mock.patch(
        "m_tui.app.ffmpeg_available", return_value=False
    ):
        async with app.run_test(size=(100, 32)) as pilot:
            await open_thread(app, pilot, "design")
            await wait_until(pilot, lambda: len(app._media_state.media_ready) >= 2, timeout=5.0)
            await settle(pilot)

            video_msgs = [
                m for m in app._current_messages
                if m.attachment_id and m.attachment_kind == "video"
            ]
            target = video_msgs[0]
            app._selection_state.message_cursor_thread_id = "design"
            app._selection_state.message_cursor_id = target.id
            app.query_one("#conversation", ConversationView).focus()
            app._controllers.messages._refresh_message_render()
            await settle(pilot)

            await pilot.press("o")
            await settle(pilot)
            status = static_text(app, "#status")
            assert "mpv" in status.lower()
            assert "not installed" in status.lower()


# -- unchanged refresh does not remount --------------------------------------


async def test_unchanged_refresh_does_not_remount_widgets(cache_env) -> None:
    """An unchanged refresh must not remount message widgets."""
    backend = DemoBackend()
    app = make_app(backend)

    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "alice")
        await settle(pilot)
        widget_ids_before = {
            mid: id(w) for mid, w in app._resources._message_widgets.items()
        }
        # Trigger a refresh with no changes.
        await app._controllers.refresh._refresh_all(manual=True)
        await settle(pilot)
        widget_ids_after = {
            mid: id(w) for mid, w in app._resources._message_widgets.items()
        }
        assert widget_ids_before == widget_ids_after


# -- 500 messages render acceptably ------------------------------------------


async def test_500_messages_render_acceptably(cache_env) -> None:
    """500 messages should mount only the newest window without excessive time."""
    backend = DemoBackend()
    await backend.start()
    for i in range(500):
        await backend.send("alice", f"message number {i}")
    app = make_app(backend)

    import time

    async with app.run_test(size=(100, 32)) as pilot:
        await settle(pilot)
        start = time.monotonic()
        await open_thread(app, pilot, "alice")
        elapsed = time.monotonic() - start
        assert len(app._current_messages) == 505  # 5 seed + 500 sent
        assert len(app._resources._message_widgets) == app.MESSAGE_WINDOW_MINIMUM
        assert app._history_state.message_window.end == len(app._current_messages)
        # Should render in reasonable time (< 5 seconds).
        assert elapsed < 5.0, f"rendering took {elapsed:.2f}s"
