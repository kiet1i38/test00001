"""Round-3 review tests: realistic media, written BEFORE the fixes.

Each test here fails on the current code and passes after the fix.
Uses realistic generated media: 4000x3000 JPEG with EXIF orientation 6,
real H.264 MP4 with audio from ffmpeg testsrc/sine.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
import shutil
import subprocess
from pathlib import Path
from unittest import mock

import pytest
from PIL import Image as PILImage
from rich.text import Text
from textual.widgets import Input, Label, Static

from m_tui.app import ConversationView, MessageWidget, MessengerApp
from m_tui.demo import DemoBackend
from m_tui.media_viewer import MediaViewer
from m_tui.media import (
    load_display_image,
    load_image_safely,
    media_cache_key,
)
from m_tui.models import Message

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
HAS_FFMPEG = FFMPEG is not None and FFPROBE is not None

skip_no_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg/ffprobe not installed")


def _make_large_jpeg(width: int = 4000, height: int = 3000, orientation: int = 6) -> bytes:
    """Create a large JPEG with EXIF orientation tag."""
    img = PILImage.new("RGB", (width, height))
    # Draw a gradient so downscaling is visible.
    pixels = img.load()
    for y in range(0, height, 10):
        for x in range(0, width, 10):
            r = (x * 255) // width
            g = (y * 255) // height
            b = ((x + y) * 255) // (width + height)
            for dy in range(10):
                for dx in range(10):
                    if x + dx < width and y + dy < height:
                        pixels[x + dx, y + dy] = (r, g, b)
    exif = img.getexif()
    exif[0x0112] = orientation
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85, exif=exif)
    return buf.getvalue()


def _make_real_mp4(path: Path, duration: float = 3.0) -> None:
    """Create a real H.264 MP4 with audio using ffmpeg testsrc+sine."""
    subprocess.run(
        [
            FFMPEG, "-y", "-v", "error",
            "-f", "lavfi", "-i", f"testsrc=duration={duration}:size=1280x720:rate=30",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-shortest",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )


def make_app(backend: DemoBackend) -> MessengerApp:
    app = MessengerApp(backend, demo=True)
    app.AUTO_REFRESH_SECONDS = 60.0
    return app


async def settle(pilot, count: int = 4) -> None:
    for _ in range(count):
        await pilot.pause()


async def wait_until(pilot, predicate, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause()
            await asyncio.sleep(0.005)


async def open_thread(app: MessengerApp, pilot, thread_id: str) -> None:
    await settle(pilot)
    await app._open_conversation(thread_id)
    await wait_until(pilot, lambda: app._conversation_state.rendered_thread_id == thread_id)
    await settle(pilot)


# ============================================================
# Item 1: PHOTOS ARE A BLUR
# ============================================================


def test_inline_image_pixel_size_derived_from_cells(tmp_path):
    """Item 1: inline images must be sized in pixels derived from cell size,
    not hardcoded 200x32 pixels. A 4000x3000 photo must NOT become 48x32 px."""
    jpeg = _make_large_jpeg(4000, 3000, orientation=1)
    path = tmp_path / "large.jpg"
    path.write_bytes(jpeg)

    # Current code: load_display_image(path) with default 200x32 PIXELS.
    # This produces a tiny, blurry image.
    img = load_display_image(path)
    # The inline box is derived from the cell size (80x16 cells x real cell
    # pixels) plus headroom; the old 1280x960 floor is gone, so the decode
    # stays near the size the chat really shows.  4000x3000 is aspect 4:3.
    from textual_image._terminal import get_cell_size

    from m_tui.media import INLINE_IMAGE_HEADROOM

    cell = get_cell_size()
    box_w = round(80 * cell.width * INLINE_IMAGE_HEADROOM)
    box_h = round(16 * cell.height * INLINE_IMAGE_HEADROOM)
    scale = min(box_w / 4000, box_h / 3000, 1.0)
    expected = (round(4000 * scale), round(3000 * scale))
    assert img.size == expected, f"inline image not cell-derived: {img.size} != {expected}"


def test_inline_image_exif_orientation_applied(tmp_path):
    """Item 1: EXIF orientation 6 (rotate 90 CW) swaps dimensions."""
    jpeg = _make_large_jpeg(4000, 3000, orientation=6)
    path = tmp_path / "rotated.jpg"
    path.write_bytes(jpeg)

    img = load_display_image(path)
    # After EXIF rotation 6: 4000x3000 becomes 3000x4000 (portrait).
    # The result should be portrait (height > width).
    assert img.size[1] > img.size[0], f"EXIF orientation not applied: {img.size}"


def test_photo_viewer_uses_larger_decode(tmp_path):
    """Item 1: MediaViewer must decode at a larger size than inline."""
    jpeg = _make_large_jpeg(4000, 3000, orientation=1)
    path = tmp_path / "large.jpg"
    path.write_bytes(jpeg)

    inline = load_display_image(path)
    # MediaViewer should use a larger decode (~2560x1600).
    # We test this by calling load_display_image with viewer-sized limits.
    viewer = load_display_image(path, max_width=2560, max_height=1600)
    assert viewer.size[0] > inline.size[0] or viewer.size[1] > inline.size[1], (
        f"viewer ({viewer.size}) should be larger than inline ({inline.size})"
    )


def test_photo_viewer_loads_own_image_off_thread(tmp_path, monkeypatch):
    """Item 1: MediaViewer must load its own image from the cache file,
    not reuse the inline thumbnail."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()
    app = make_app(backend)

    async def run_test():
        async with app.run_test(size=(100, 32)) as pilot:
            await open_thread(app, pilot, "design")
            await wait_until(pilot, lambda: len(app._media_state.media_images) >= 1, timeout=10.0)
            await settle(pilot)

            # Find a photo message.
            photo_msgs = [
                m for m in app._current_messages
                if m.attachment_id and m.attachment_kind == "image"
            ]
            assert photo_msgs
            target = photo_msgs[0]
            cache_key = app._controllers.size_cache._cache_key_for(target)
            inline_img = app._media_state.media_images.get(cache_key)
            assert inline_img is not None

            # Open the photo viewer — it should load its own larger image.
            app._selection_state.message_cursor_thread_id = "design"
            app._selection_state.message_cursor_id = target.id
            app.query_one("#conversation", ConversationView).focus()
            app._controllers.messages._refresh_message_render(force=True)
            await settle(pilot)

            await pilot.press("o")
            await wait_until(pilot, lambda: isinstance(app.screen, MediaViewer))

            viewer = app.screen
            assert isinstance(viewer, MediaViewer)
            await wait_until(pilot, lambda: viewer._photo_image is not None)
            # The viewer's image should be different (larger) from inline.
            viewer_img = viewer._photo_image
            assert viewer_img is not inline_img, "viewer must load its own image"

    asyncio.run(run_test())


def test_inline_image_memory_bound(tmp_path, monkeypatch):
    """Item 1: decoded inline images stay within the shared byte budget."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setattr("m_tui.app.MAX_DECODED_IMAGE_BYTES", 500_000)
    backend = DemoBackend()
    app = make_app(backend)

    async def run_test():
        async with app.run_test(size=(100, 32)) as pilot:
            await open_thread(app, pilot, "alice")
            # Simulate 50 images being loaded via the proper code path.
            from m_tui.media import store_in_cache
            for i in range(50):
                png = PILImage.new("RGB", (100, 80), (i % 256, 0, 0))
                buf = io.BytesIO()
                png.save(buf, format="PNG")
                store_in_cache("alice", f"att-{i}", buf.getvalue())
                cache_key = media_cache_key("alice", f"att-{i}")
                app._media_state.media_ready[cache_key] = Path(
                    str(tmp_path / "m-tui" / "media" / cache_key)
                )
                app._media_state.media_detected[cache_key] = "image"
                # Trigger decode via the proper path (which calls LRU eviction).
                await app._controllers.decoder._do_load_media_image(cache_key, app._media_state.media_ready[cache_key])

            assert len(app._media_state.media_images) < 50
            assert sum(app._media_state.media_decoded_bytes.values()) <= 500_000

    asyncio.run(run_test())


# ============================================================
# Item 2: EVERY REAL VIDEO IS MARKED FAILED
# ============================================================


@skip_no_ffmpeg
async def test_real_mp4_not_marked_failed(tmp_path, monkeypatch):
    """Item 2: a real H.264 MP4 must NOT be marked as failed.
    Currently _do_load_media_image runs load_display_image on the MP4
    itself, Pillow raises, and _media_failed is set."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()

    # Create a real MP4 and add it to the demo backend.
    mp4_path = tmp_path / "real_video.mp4"
    _make_real_mp4(mp4_path, duration=2.0)
    mp4_data = mp4_path.read_bytes()

    # Inject the MP4 into the design thread.
    thread = backend._threads["design"]
    att_id = thread.next_attachment_id()
    thread.attachments[att_id] = mp4_data
    thread.messages.append(
        Message(
            sender="Jonas",
            text="Shared a video: real.mp4",
            attachment_id=att_id,
            id=thread.next_message_id(),
            from_me=False,
            attachment_kind="video",
            attachment_size=len(mp4_data),
        )
    )

    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "design")
        # Wait for the video to be processed.
        cache_key = media_cache_key("design", att_id)
        await wait_until(
            pilot,
            lambda: cache_key in app._media_state.media_ready or cache_key in app._downloads.media_failed,
            timeout=15.0,
        )
        await settle(pilot, count=10)

        # The video must NOT be in the failed set.
        assert cache_key not in app._downloads.media_failed, (
            f"real MP4 was marked failed: {app._downloads.media_failed}"
        )
        assert cache_key in app._media_state.media_ready


@skip_no_ffmpeg
async def test_real_mp4_shows_poster_and_hint(tmp_path, monkeypatch):
    """Item 2: real MP4 shows poster picture + correct hint, stays playable."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()

    mp4_path = tmp_path / "real_video.mp4"
    _make_real_mp4(mp4_path, duration=2.0)
    mp4_data = mp4_path.read_bytes()

    thread = backend._threads["design"]
    att_id = thread.next_attachment_id()
    thread.attachments[att_id] = mp4_data
    thread.messages.append(
        Message(
            sender="Jonas",
            text="Shared a video: real.mp4",
            attachment_id=att_id,
            id=thread.next_message_id(),
            from_me=False,
            attachment_kind="video",
            attachment_size=len(mp4_data),
        )
    )

    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "design")
        cache_key = media_cache_key("design", att_id)
        await wait_until(
            pilot,
            lambda: cache_key in app._media_state.media_ready,
            timeout=15.0,
        )
        # Wait for poster image to load.
        await wait_until(
            pilot,
            lambda: cache_key in app._media_state.media_poster_images,
            timeout=10.0,
        )
        await settle(pilot)

        # Check the hint text.
        media_text, media_img, media_kind = app._controllers.presentation._media_display_for(
            next(m for m in app._current_messages if m.attachment_id == att_id)
        )
        assert media_text is not None
        assert "press o to play" in media_text
        assert "0:00" not in media_text, "unknown duration must be omitted, not 0:00"
        assert media_img is not None, "poster image must be shown"
        assert media_kind == "video"


@skip_no_ffmpeg
async def test_real_mp4_plays_fullscreen_with_f(tmp_path, monkeypatch):
    """Item 2: 'f' on a real MP4 calls mpv with the cached path."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()

    mp4_path = tmp_path / "real_video.mp4"
    _make_real_mp4(mp4_path, duration=2.0)
    mp4_data = mp4_path.read_bytes()

    thread = backend._threads["design"]
    att_id = thread.next_attachment_id()
    thread.attachments[att_id] = mp4_data
    thread.messages.append(
        Message(
            sender="Jonas",
            text="Shared a video: real.mp4",
            attachment_id=att_id,
            id=thread.next_message_id(),
            from_me=False,
            attachment_kind="video",
            attachment_size=len(mp4_data),
        )
    )

    app = make_app(backend)

    @contextlib.contextmanager
    def fake_suspend():
        yield

    real_run = subprocess.run
    mpv_calls: list[list[str]] = []

    def tracking_run(args, **kwargs):
        if args and args[0] == "mpv":
            mpv_calls.append(list(args))
            return subprocess.CompletedProcess(args=args, returncode=0)
        return real_run(args, **kwargs)

    with mock.patch("m_tui.app.subprocess.run", side_effect=tracking_run), mock.patch(
        "m_tui.app.mpv_available", return_value=True
    ), mock.patch.object(app, "suspend", fake_suspend):
        async with app.run_test(size=(100, 32)) as pilot:
            await open_thread(app, pilot, "design")
            cache_key = media_cache_key("design", att_id)
            await wait_until(
                pilot, lambda: cache_key in app._media_state.media_ready, timeout=15.0
            )
            await settle(pilot)

            # Select the video message.
            video_msg = next(
                m for m in app._current_messages if m.attachment_id == att_id
            )
            app._selection_state.message_cursor_thread_id = "design"
            app._selection_state.message_cursor_id = video_msg.id
            app.query_one("#conversation", ConversationView).focus()
            app._controllers.messages._refresh_message_render(force=True)
            await settle(pilot)

            await pilot.press("f")
            await settle(pilot)

            assert len(mpv_calls) == 1, f"expected 1 mpv call, got {len(mpv_calls)}"
            args = mpv_calls[0]
            # The path must be the cached file, absolute.
            assert os.path.isabs(args[-1])
            assert "m-tui" in args[-1] and "media" in args[-1]


@skip_no_ffmpeg
async def test_real_mp4_from_disk_cache(tmp_path, monkeypatch):
    """Item 2: starting from disk cache (no RPC), video still works."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))

    # Pre-populate cache with a real MP4.
    mp4_path = tmp_path / "real_video.mp4"
    _make_real_mp4(mp4_path, duration=2.0)
    mp4_data = mp4_path.read_bytes()

    from m_tui.media import store_in_cache, media_cache_path
    store_in_cache("design", "att-cached-video", mp4_data)

    backend = DemoBackend()
    thread = backend._threads["design"]
    thread.messages.append(
        Message(
            sender="Jonas",
            text="Shared a video: cached.mp4",
            attachment_id="att-cached-video",
            id=thread.next_message_id(),
            from_me=False,
            attachment_kind="video",
            attachment_size=len(mp4_data),
        )
    )
    # Don't put the data in thread.attachments — force disk cache path.

    download_called = False
    original_download = backend.download
    async def tracking_download(tid, aid, path):
        nonlocal download_called
        if aid == "att-cached-video":
            download_called = True
        await original_download(tid, aid, path)
    backend.download = tracking_download

    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "design")
        cache_key = media_cache_key("design", "att-cached-video")
        await wait_until(
            pilot, lambda: cache_key in app._media_state.media_ready, timeout=10.0
        )
        await settle(pilot, count=10)

        assert not download_called, "disk cache should avoid RPC"
        assert cache_key not in app._downloads.media_failed


async def test_video_without_ffmpeg_still_playable(tmp_path, monkeypatch):
    """Item 2: missing ffmpeg must still show the play hint, not 'failed'."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setattr("m_tui.app.ffmpeg_available", lambda: False)

    backend = DemoBackend()
    # Use the demo's existing GIF-as-video.
    app = make_app(backend)

    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "design")
        await wait_until(pilot, lambda: len(app._media_state.media_ready) >= 1, timeout=10.0)
        await settle(pilot, count=10)

        # Find the video message.
        video_msgs = [
            m for m in app._current_messages
            if m.attachment_id and m.attachment_kind == "video"
        ]
        assert video_msgs
        for msg in video_msgs:
            cache_key = app._controllers.size_cache._cache_key_for(msg)
            assert cache_key not in app._downloads.media_failed, (
                f"video marked failed without ffmpeg: {cache_key}"
            )
            media_text, _, _ = app._controllers.presentation._media_display_for(msg)
            assert media_text is not None
            assert "press o to play" in media_text


# ============================================================
# Item 3: RETURNING FROM VIDEO WIPES THE APP
# ============================================================


@skip_no_ffmpeg
async def test_returning_from_fullscreen_video_preserves_app_state(tmp_path, monkeypatch):
    """Item 3: returning from full-screen mpv must NOT wipe app state.
    Currently self.refresh(recompose=True) on the App rebuilds everything."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()

    mp4_path = tmp_path / "real_video.mp4"
    _make_real_mp4(mp4_path, duration=2.0)
    mp4_data = mp4_path.read_bytes()

    thread = backend._threads["design"]
    att_id = thread.next_attachment_id()
    thread.attachments[att_id] = mp4_data
    thread.messages.append(
        Message(
            sender="Jonas",
            text="Shared a video: real.mp4",
            attachment_id=att_id,
            id=thread.next_message_id(),
            from_me=False,
            attachment_kind="video",
            attachment_size=len(mp4_data),
        )
    )

    app = make_app(backend)

    @contextlib.contextmanager
    def fake_suspend():
        yield

    with mock.patch("m_tui.app.subprocess.run") as mock_run, mock.patch(
        "m_tui.app.mpv_available", return_value=True
    ), mock.patch.object(app, "suspend", fake_suspend):
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0)
        async with app.run_test(size=(100, 32)) as pilot:
            await open_thread(app, pilot, "design")
            cache_key = media_cache_key("design", att_id)
            await wait_until(
                pilot, lambda: cache_key in app._media_state.media_ready, timeout=15.0
            )
            await settle(pilot)

            # Set up state: draft, selection, scroll.
            composer = app.query_one("#composer", Input)
            composer.value = "my draft text"
            await settle(pilot)

            video_msg = next(
                m for m in app._current_messages if m.attachment_id == att_id
            )
            app._selection_state.message_cursor_thread_id = "design"
            app._selection_state.message_cursor_id = video_msg.id
            app.query_one("#conversation", ConversationView).focus()
            app._controllers.messages._refresh_message_render(force=True)
            await settle(pilot)

            # Capture state before.
            title_before = app.query_one("#chat-title", Static).content
            inbox_count_before = len(app.query("ConversationItem"))
            widgets_before = dict(app._resources._message_widgets)
            draft_before = composer.value
            selected_before = app._selected_id
            cursor_before = app._selection_state.message_cursor_id
            message_count_before = len(app._current_messages)

            # Play the video full screen.
            await pilot.press("f")
            await settle(pilot, count=10)

            # Capture state after.
            title_after = app.query_one("#chat-title", Static).content
            inbox_count_after = len(app.query("ConversationItem"))
            widgets_after = dict(app._resources._message_widgets)
            draft_after = composer.value
            selected_after = app._selected_id
            cursor_after = app._selection_state.message_cursor_id
            message_count_after = len(app._current_messages)

            # All state must be preserved.
            assert title_after == title_before, "chat title changed"
            assert inbox_count_after == inbox_count_before, "inbox rows changed"
            assert draft_after == draft_before, "draft was wiped"
            assert selected_after == selected_before, "selected chat changed"
            assert cursor_after == cursor_before, "message cursor changed"
            assert message_count_after == message_count_before, "messages changed"
            assert set(widgets_after.keys()) == set(widgets_before.keys()), (
                "message widgets were rebuilt"
            )
            assert not composer.disabled, "composer was disabled"


@skip_no_ffmpeg
async def test_returning_from_video_nonzero_exit(tmp_path, monkeypatch):
    """Item 3: mpv exiting nonzero shows a message but preserves state."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()

    mp4_path = tmp_path / "real_video.mp4"
    _make_real_mp4(mp4_path, duration=2.0)
    mp4_data = mp4_path.read_bytes()

    thread = backend._threads["design"]
    att_id = thread.next_attachment_id()
    thread.attachments[att_id] = mp4_data
    thread.messages.append(
        Message(
            sender="Jonas",
            text="Shared a video: real.mp4",
            attachment_id=att_id,
            id=thread.next_message_id(),
            from_me=False,
            attachment_kind="video",
            attachment_size=len(mp4_data),
        )
    )

    app = make_app(backend)

    @contextlib.contextmanager
    def fake_suspend():
        yield

    with mock.patch("m_tui.app.subprocess.run") as mock_run, mock.patch(
        "m_tui.app.mpv_available", return_value=True
    ), mock.patch.object(app, "suspend", fake_suspend):
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=1)
        async with app.run_test(size=(100, 32)) as pilot:
            await open_thread(app, pilot, "design")
            cache_key = media_cache_key("design", att_id)
            await wait_until(
                pilot, lambda: cache_key in app._media_state.media_ready, timeout=15.0
            )
            await settle(pilot)

            composer = app.query_one("#composer", Input)
            composer.value = "draft"
            await settle(pilot)

            video_msg = next(
                m for m in app._current_messages if m.attachment_id == att_id
            )
            app._selection_state.message_cursor_thread_id = "design"
            app._selection_state.message_cursor_id = video_msg.id
            app.query_one("#conversation", ConversationView).focus()
            app._controllers.messages._refresh_message_render(force=True)
            await settle(pilot)

            await pilot.press("f")
            await settle(pilot, count=10)

            # State preserved despite nonzero exit.
            assert composer.value == "draft"
            assert app._selected_id == "design"
            # Error message shown.
            status = app.query_one("#status", Static).content
            status_text = status.plain if isinstance(status, Text) else str(status)
            assert "code 1" in status_text or "exit" in status_text.lower()


@skip_no_ffmpeg
async def test_returning_from_video_oserror(tmp_path, monkeypatch):
    """Item 3: OSError launching mpv preserves state."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()

    mp4_path = tmp_path / "real_video.mp4"
    _make_real_mp4(mp4_path, duration=2.0)
    mp4_data = mp4_path.read_bytes()

    thread = backend._threads["design"]
    att_id = thread.next_attachment_id()
    thread.attachments[att_id] = mp4_data
    thread.messages.append(
        Message(
            sender="Jonas",
            text="Shared a video: real.mp4",
            attachment_id=att_id,
            id=thread.next_message_id(),
            from_me=False,
            attachment_kind="video",
            attachment_size=len(mp4_data),
        )
    )

    app = make_app(backend)

    @contextlib.contextmanager
    def fake_suspend():
        yield

    with mock.patch("m_tui.app.subprocess.run") as mock_run, mock.patch(
        "m_tui.app.mpv_available", return_value=True
    ), mock.patch.object(app, "suspend", fake_suspend):
        mock_run.side_effect = OSError("mpv not found")
        async with app.run_test(size=(100, 32)) as pilot:
            await open_thread(app, pilot, "design")
            cache_key = media_cache_key("design", att_id)
            await wait_until(
                pilot, lambda: cache_key in app._media_state.media_ready, timeout=15.0
            )
            await settle(pilot)

            composer = app.query_one("#composer", Input)
            composer.value = "draft"
            await settle(pilot)

            video_msg = next(
                m for m in app._current_messages if m.attachment_id == att_id
            )
            app._selection_state.message_cursor_thread_id = "design"
            app._selection_state.message_cursor_id = video_msg.id
            app.query_one("#conversation", ConversationView).focus()
            app._controllers.messages._refresh_message_render(force=True)
            await settle(pilot)

            await pilot.press("f")
            await settle(pilot, count=10)

            assert composer.value == "draft"
            assert app._selected_id == "design"


# ============================================================
# Item 4: SCROLL anchor on first visible widget
# ============================================================


async def test_scroll_anchor_when_image_above_loads(tmp_path, monkeypatch):
    """Item 4: when scrolled up and an image ABOVE the viewport loads,
    the first visible message must stay at the same on-screen y."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()
    await backend.start()

    # Create a long chat with an image near the top.
    for i in range(30):
        await backend.send("alice", f"message {i}")

    # Add an image at position 5.
    png = PILImage.new("RGB", (200, 400), (255, 0, 0))  # Tall image.
    buf = io.BytesIO()
    png.save(buf, format="PNG")
    thread = backend._threads["alice"]
    att_id = thread.next_attachment_id()
    thread.attachments[att_id] = buf.getvalue()
    thread.messages.insert(
        5,
        Message(
            sender="Alice",
            text="tall image",
            attachment_id=att_id,
            id=thread.next_message_id(),
            from_me=False,
            attachment_kind="image",
            attachment_size=len(buf.getvalue()),
        ),
    )

    app = make_app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_thread(app, pilot, "alice")
        view = app.query_one("#conversation", ConversationView)
        view.release_anchor()
        image_widget = next(
            widget for widget in app._resources._message_widgets.values()
            if widget.message.attachment_id == att_id
        )
        view.scroll_to(y=image_widget.virtual_region.y, animate=False)
        await wait_until(pilot, lambda: len(app._media_state.media_ready) >= 1, timeout=10.0)
        await settle(pilot)

        # Scroll to the middle.
        view.scroll_to(y=10, animate=False)
        await settle(pilot)

        # Find the first visible message widget and its on-screen y.
        scroll_y = view.scroll_offset.y
        first_visible_y = None
        first_visible_key = None
        for key, widget in app._resources._message_widgets.items():
            wy = widget.virtual_region.y
            if wy >= scroll_y:
                first_visible_y = wy - scroll_y
                first_visible_key = key
                break

        assert first_visible_key is not None

        # Trigger a re-render (simulating image load above).
        app._controllers.messages._refresh_message_render(force=True)
        await settle(pilot, count=10)

        # The first visible widget should still be at the same on-screen y.
        new_scroll_y = view.scroll_offset.y
        new_widget = app._resources._message_widgets.get(first_visible_key)
        assert new_widget is not None
        new_y = new_widget.virtual_region.y - new_scroll_y
        assert abs(new_y - first_visible_y) <= 2, (
            f"scroll jumped: was at y={first_visible_y}, now at y={new_y}"
        )


async def test_scroll_stays_at_bottom_after_image_loads(tmp_path, monkeypatch):
    """At the bottom the view follows content that grows; once the user has
    scrolled up, the same growth leaves the view where it was."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()
    await backend.start()

    for i in range(30):
        await backend.send("alice", f"message {i}")

    app = make_app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_thread(app, pilot, "alice")
        await settle(pilot)

        view = app.query_one("#conversation", ConversationView)
        assert view.max_scroll_y > 0, "need scrollable content"

        scroll_calls: list[str] = []
        orig_scroll_to_end = app._controllers.scroll._scroll_to_end
        def spy_scroll_to_end(thread_id: str) -> None:
            scroll_calls.append(thread_id)
            orig_scroll_to_end(thread_id)
        app._controllers.scroll._scroll_to_end = spy_scroll_to_end

        # Case 1: scroll at the bottom -> was_at_bottom detected.
        view.scroll_y = view.max_scroll_y
        await settle(pilot)
        scroll_calls.clear()
        app._controllers.messages._render_messages(
            "alice", app._current_messages, preserve_scroll=True, force=True
        )
        await settle(pilot, count=5)
        assert len(scroll_calls) >= 1, (
            "at bottom: expected _scroll_to_end to be scheduled"
        )

        app.query(".message-widget").last().styles.min_height = 16
        await wait_until(pilot, lambda: view.scroll_y == view.max_scroll_y)

        # Case 2: scrolled up -> was_at_bottom NOT detected, raw offset
        # restored instead.
        view.scroll_to(y=0, animate=False)
        await settle(pilot)
        scroll_calls.clear()
        app._controllers.messages._render_messages(
            "alice", app._current_messages, preserve_scroll=True, force=True
        )
        await settle(pilot, count=5)
        assert len(scroll_calls) == 0, (
            "scrolled up: _scroll_to_end must NOT be scheduled"
        )


# ============================================================
# Item 5: VISIBLE SELECTION with long chat scrolled up
# ============================================================


async def test_visible_selection_scrolled_up(tmp_path, monkeypatch):
    """Item 5: with a long chat scrolled up, Up selects the lowest
    VISIBLE message, not the newest."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()
    await backend.start()

    for i in range(50):
        await backend.send("alice", f"message number {i}")

    app = make_app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_thread(app, pilot, "alice")
        await settle(pilot)

        view = app.query_one("#conversation", ConversationView)
        # Scroll up significantly.
        view.scroll_to(y=5, animate=False)
        await settle(pilot)

        # Clear focus and selection.
        app.set_focus(None)
        app._controllers.selection._clear_message_selection()
        await settle(pilot)

        # Press Up — should select the lowest VISIBLE message.
        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id is not None)
        await settle(pilot)

        selected_id = app._selection_state.message_cursor_id
        assert selected_id is not None

        # The selected message must be visible on screen.
        scroll_y = view.scroll_offset.y
        view_height = view.content_region.height or view.size.height or 24
        selected_widget = None
        for (key_id, _aid, _occ), widget in app._resources._message_widgets.items():
            if key_id == selected_id:
                selected_widget = widget
                break
        assert selected_widget is not None
        widget_y = selected_widget.virtual_region.y
        assert scroll_y <= widget_y < scroll_y + view_height, (
            f"selected message at y={widget_y} not visible "
            f"(viewport: {scroll_y}..{scroll_y + view_height})"
        )

        # It must be the LOWEST visible message (not the newest).
        all_ids = app._controllers.selection._selectable_message_ids()
        selected_idx = all_ids.index(selected_id)
        assert selected_idx < len(all_ids) - 1, (
            "selected the newest message instead of lowest visible"
        )


# ============================================================
# Item 6: UNSEND CLEANUP only on actual unsent/removed
# ============================================================


async def test_unsend_cleanup_only_on_actual_unsent(tmp_path, monkeypatch):
    """Item 6: cache is NOT deleted when a message merely drops out of
    the loaded window. Only deleted when marked unsent or attachment
    removed while message still present."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()
    await backend.start()

    # Send an image.
    png = PILImage.new("RGB", (100, 80), (255, 0, 0))
    buf = io.BytesIO()
    png.save(buf, format="PNG")
    src = tmp_path / "img.png"
    src.write_bytes(buf.getvalue())
    await backend.send_attachment("alice", str(src), image=True)

    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "alice")
        await wait_until(pilot, lambda: len(app._media_state.media_ready) >= 1, timeout=10.0)
        await settle(pilot)

        # Find the image message and its cache key.
        img_msgs = [
            m for m in app._current_messages
            if m.attachment_id and m.attachment_kind == "image"
        ]
        assert img_msgs
        target = img_msgs[-1]
        cache_key = media_cache_key("alice", target.attachment_id)
        assert cache_key in app._media_state.media_ready
        cached_path = app._media_state.media_ready[cache_key]
        assert cached_path.exists()

        # Simulate the message dropping out of the loaded window
        # (e.g., pagination) WITHOUT being unsent.
        # The message still exists in the backend, just not in _current_messages.
        app._current_messages = [
            m for m in app._current_messages if m.id != target.id
        ]
        # Trigger a reload that brings the message back.
        await app._load_messages("alice", preserve_scroll=True)
        await settle(pilot)

        # The cache must NOT have been deleted — the message wasn't unsent.
        assert cached_path.exists(), (
            "cache deleted for message that merely dropped out of window"
        )


async def test_unsend_cleanup_on_actual_unsent(tmp_path, monkeypatch):
    """Item 6: cache IS deleted when message is marked unsent."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()
    await backend.start()

    png = PILImage.new("RGB", (100, 80), (255, 0, 0))
    buf = io.BytesIO()
    png.save(buf, format="PNG")
    src = tmp_path / "img.png"
    src.write_bytes(buf.getvalue())
    await backend.send_attachment("alice", str(src), image=True)

    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "alice")
        await wait_until(pilot, lambda: len(app._media_state.media_ready) >= 1, timeout=10.0)
        await settle(pilot)

        img_msgs = [
            m for m in app._current_messages
            if m.attachment_id and m.attachment_kind == "image" and m.from_me
        ]
        assert img_msgs
        target = img_msgs[-1]
        cache_key = media_cache_key("alice", target.attachment_id)
        cached_path = app._media_state.media_ready[cache_key]

        # Actually unsend the message.
        await backend.unsend("alice", target.id)
        await app._controllers.refresh._refresh_all(manual=True)
        await settle(pilot)

        # Cache must be deleted.
        assert not cached_path.exists(), "cache not deleted on actual unsent"
        assert cache_key not in app._media_state.media_ready


async def test_unsend_during_inflight_download(tmp_path, monkeypatch):
    """Item 6: unsend during an in-flight download must not bring the
    file or picture back."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()
    await backend.start()

    png = PILImage.new("RGB", (100, 80), (255, 0, 0))
    buf = io.BytesIO()
    png.save(buf, format="PNG")
    src = tmp_path / "img.png"
    src.write_bytes(buf.getvalue())
    await backend.send_attachment("alice", str(src), image=True)

    # Block the download.
    download_started = asyncio.Event()
    download_release = asyncio.Event()
    original_download = backend.download

    async def slow_download(tid, aid, path):
        download_started.set()
        await download_release.wait()
        await original_download(tid, aid, path)

    backend.download = slow_download

    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "alice")
        await asyncio.wait_for(download_started.wait(), timeout=5.0)

        # Find the message being downloaded.
        img_msgs = [
            m for m in app._current_messages
            if m.attachment_id and m.attachment_kind == "image"
        ]
        assert img_msgs
        target = img_msgs[-1]
        cache_key = media_cache_key("alice", target.attachment_id)

        # Unsend while download is in flight.
        await backend.unsend("alice", target.id)
        download_release.set()
        await app._controllers.refresh._refresh_all(manual=True)
        await settle(pilot, count=10)

        # The late download result must NOT bring the file back.
        assert cache_key not in app._media_state.media_ready, (
            "late download result resurrected the cache"
        )


# ============================================================
# Item 9: REACTION EMOJI DISPLAY
# ============================================================


def test_display_emoji_bare_heart():
    """Item 9: bare U+2764 gets FE0F appended for display."""
    from m_tui.app import _display_emoji
    assert _display_emoji("\u2764") == "\u2764\ufe0f"


def test_display_emoji_already_has_fe0f():
    """Item 9: U+2764 U+FE0F is left unchanged."""
    from m_tui.app import _display_emoji
    assert _display_emoji("\u2764\ufe0f") == "\u2764\ufe0f"


def test_display_emoji_poop_unchanged():
    """Item 9: U+1F4A9 (already emoji presentation) is unchanged."""
    from m_tui.app import _display_emoji
    assert _display_emoji("\U0001F4A9") == "\U0001F4A9"


def test_display_emoji_skin_tone_unchanged():
    """Item 9: skin-tone sequences are left alone."""
    from m_tui.app import _display_emoji
    # 👍🏽 = U+1F44D U+1F3FD
    emoji = "\U0001F44D\U0001F3FD"
    assert _display_emoji(emoji) == emoji


def test_display_emoji_zwj_sequence_unchanged():
    """Item 9: ZWJ sequences are left alone."""
    from m_tui.app import _display_emoji
    # 👨‍👩‍👧‍👦 = family ZWJ sequence
    emoji = "\U0001F468\u200d\U0001F469\u200d\U0001F467\u200d\U0001F466"
    assert _display_emoji(emoji) == emoji


def test_display_emoji_flag_unchanged():
    """Item 9: flag sequences are left alone."""
    from m_tui.app import _display_emoji
    # 🇺🇸 = U+1F1FA U+1F1F8
    emoji = "\U0001F1FA\U0001F1F8"
    assert _display_emoji(emoji) == emoji


def test_display_emoji_keycap_unchanged():
    """Item 9: keycap sequences are left alone."""
    from m_tui.app import _display_emoji
    # 1️⃣ = U+0031 U+FE0F U+20E3
    emoji = "1\ufe0f\u20e3"
    assert _display_emoji(emoji) == emoji


def test_display_emoji_model_value_unchanged():
    """Item 9: the model value is never modified."""
    from m_tui.app import _display_emoji
    from m_tui.models import Reaction
    r = Reaction(emoji="\u2764", count=1, mine=False)
    _ = _display_emoji(r.emoji)
    assert r.emoji == "\u2764", "model value must not be modified"


async def test_reaction_line_has_gap_before_count(tmp_path, monkeypatch):
    """Item 9: rendered reactions line has a visible gap before the count."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()
    app = make_app(backend)

    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "alice")
        messages = await backend.messages("alice")
        target = messages[0]
        await backend.react("alice", target.id, "\u2764")
        await app._controllers.refresh._refresh_all(manual=True)
        await settle(pilot)

        # Find the reactions Static and check its content.
        for widget in app._resources._message_widgets.values():
            for child in widget.children:
                if isinstance(child, Static) and child.has_class("reactions"):
                    content = child.content
                    if isinstance(content, Text):
                        plain = content.plain
                        # Should have "❤️ 1" (with FE0F and space before count).
                        assert "\u2764\ufe0f 1" in plain or "\u2764 1" in plain, (
                            f"reaction line missing gap: {plain!r}"
                        )
                    break


# ============================================================
# Item 10: Generated file names + click on empty space
# ============================================================


def test_generated_caption_hidden_for_image():
    """Item 10a: generated captions are hidden for image messages."""
    from m_tui.app import _is_generated_caption
    assert _is_generated_caption("Shared an image: photo.jpg", "image")
    assert _is_generated_caption("Shared a file: video-123.mp4", "video")
    assert _is_generated_caption("Shared an attachment", "image")
    assert not _is_generated_caption("Check out this photo!", "image")


def test_generated_caption_hidden_for_files():
    """File/audio messages hide the generated caption too: the compact
    file/audio row replaces it, so no doubled 'Shared a file:' line."""
    from m_tui.app import _is_generated_caption
    assert _is_generated_caption("Shared a file: doc.pdf", "file")
    assert _is_generated_caption("Shared a file: song.mp3", "audio")
    assert not _is_generated_caption("See the attached report", "file")


def test_kind_label():
    """Item 10a: kind labels are correct."""
    from m_tui.app import _kind_label
    assert _kind_label("image") == "Photo"
    assert _kind_label("video") == "Video"
    assert _kind_label("video", detected="gif") == "GIF"
    assert _kind_label("file") == "Attachment"


async def test_click_empty_space_then_up_selects_newest(tmp_path, monkeypatch):
    """Item 10b: clicking blank space below messages, then Up selects newest."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()
    app = make_app(backend)

    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "alice")
        messages = await backend.messages("alice")
        view = app.query_one("#conversation", ConversationView)

        # Click on blank space (below the last message).
        # Use a y coordinate near the bottom of the view's content area.
        view_height = view.content_region.height or view.size.height or 20
        click_y = max(1, view_height - 3)
        await pilot.click("#conversation", offset=(5, click_y))
        await settle(pilot)

        # The view should have focus.
        assert app.focused is view, f"focus is {app.focused}, expected ConversationView"

        # First Up selects the newest message.
        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id is not None)
        assert app._selection_state.message_cursor_id == messages[-1].id, (
            f"expected newest {messages[-1].id}, got {app._selection_state.message_cursor_id}"
        )

        # Next Up moves one further up.
        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id == messages[-2].id)

        # Esc returns to composer.
        await pilot.press("escape")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id is None)
        assert app.focused is app.query_one("#composer", Input)


async def test_click_empty_space_then_down_focuses_composer(tmp_path, monkeypatch):
    """Correction to F/10b: clicking blank space, then Down focuses the composer.

    With no message selected, Down returns to the composer (draft kept)
    instead of selecting a message. Up still selects.
    """
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()
    app = make_app(backend)

    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "alice")
        view = app.query_one("#conversation", ConversationView)

        view_height = view.content_region.height or view.size.height or 20
        click_y = max(1, view_height - 3)
        await pilot.click("#conversation", offset=(5, click_y))
        await settle(pilot)
        assert app.focused is view

        # Set a draft so we can verify it is kept.
        composer = app.query_one("#composer", Input)
        composer.value = "hello draft"
        app._save_draft()

        # Down with nothing selected focuses the composer, does NOT select.
        await pilot.press("down")
        await settle(pilot)
        assert app._selection_state.message_cursor_id is None, "Down must not select a message"
        assert app.focused is composer, f"expected composer focus, got {app.focused}"
        assert composer.value == "hello draft", "draft must be kept"

        # Typing goes into the composer.
        await pilot.press("x")
        await settle(pilot)
        assert "x" in composer.value


async def test_attachment_picker_no_raw_ids(tmp_path, monkeypatch):
    """Item 10a: F5 save picker does not show raw attachment ids."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()
    await backend.start()

    # Send two files to trigger the picker.
    f1 = tmp_path / "a.txt"
    f1.write_bytes(b"aaa")
    f2 = tmp_path / "b.txt"
    f2.write_bytes(b"bbb")
    await backend.send_attachment("alice", str(f1), image=False)
    await backend.send_attachment("alice", str(f2), image=False)

    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "alice")
        await settle(pilot)

        await pilot.press("f5")
        await wait_until(pilot, lambda: app._lifecycle.modal_depth > 0)
        await settle(pilot)

        from m_tui.app import AttachmentPicker, AttachmentItem
        picker = app.screen
        assert isinstance(picker, AttachmentPicker)
        for item in picker.query(AttachmentItem):
            label = item.query_one(Label).content
            plain = label.plain if isinstance(label, Text) else str(label)
            # No raw attachment id (att-...) in the label.
            assert "att-" not in plain, f"raw id shown: {plain!r}"
