"""Real-media and protocol tests for inline video playback."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image as PILImage
from textual.geometry import Size
from textual.widgets import Input, Static

from m_tui.app import ConversationView, MessengerApp
from m_tui.media_viewer import MediaViewer
from m_tui.inline_video import (
    InlineVideoWidget,
    VideoFrame,
    build_audio_mpv_args,
    build_ffmpeg_args,
)
from m_tui.media import build_mpv_args, media_cache_key, media_cache_path, probe_video_metadata
from m_tui.media_size import SINGLE_MEDIA_MAX_HEIGHT, media_cell_box
from m_tui.models import Conversation, Message, Reaction


pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe not installed",
)


def _run_media(args: list[str]) -> None:
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    subprocess.run(args, check=True, capture_output=True, timeout=120, env=env)


@pytest.fixture(scope="module")
def media_files(tmp_path_factory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("inline-media")
    main = root / "main-12s.mp4"
    _run_media([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=duration=12:size=1280x720:rate=30",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", str(main),
    ])
    rotated_base = root / "rotated-base.mp4"
    rotated = root / "rotated.mp4"
    _run_media([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=duration=2:size=320x240:rate=15",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(rotated_base),
    ])
    _run_media([
        "ffmpeg", "-y", "-v", "error", "-display_rotation", "90",
        "-i", str(rotated_base), "-c", "copy", str(rotated),
    ])
    no_audio = root / "no-audio.mp4"
    _run_media([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=duration=1:size=320x240:rate=15",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(no_audio),
    ])
    gif = root / "animation.gif"
    _run_media([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=duration=1:size=64x48:rate=10",
        "-loop", "0", str(gif),
    ])
    return {"main": main, "rotated": rotated, "no_audio": no_audio, "gif": gif}


class _Backend:
    def __init__(self, messages: list[Message], attachments: dict[str, Path]) -> None:
        self.message_data = {"t1": list(messages), "t2": [Message("Bob", "other", id="other")]}
        self.attachments = attachments
        self.downloads: list[str] = []
        self.sent: list[str] = []
        self.closed = False

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        self.closed = True

    async def conversations(self) -> list[Conversation]:
        return [Conversation("t1", "One", ""), Conversation("t2", "Two", "")]

    async def messages(self, thread_id: str) -> list[Message]:
        return list(self.message_data.get(thread_id, []))

    async def download(self, thread_id: str, attachment_id: str, path: str) -> None:
        self.downloads.append(attachment_id)
        shutil.copyfile(self.attachments[attachment_id], path)

    async def send(self, thread_id: str, text: str) -> None:
        self.sent.append(text)
        self.message_data[thread_id].append(Message("You", text, id=f"sent-{len(self.sent)}"))

    async def reply(self, thread_id: str, message_id: str, text: str) -> None:
        await self.send(thread_id, text)

    async def react(self, thread_id: str, message_id: str, emoji: str) -> None:
        for message in self.message_data[thread_id]:
            if message.id == message_id:
                message.reactions.append(Reaction(emoji, 1))

    async def unsend(self, thread_id: str, message_id: str) -> None:
        for message in self.message_data[thread_id]:
            if message.id == message_id:
                message.unsent = True
                message.attachment_id = ""
                message.attachment_kind = ""

    async def send_attachment(self, thread_id: str, path: str, *, image: bool) -> None:
        pass


def _message(message_id: str, attachment_id: str, path: Path, *, kind: str = "video", own: bool = False) -> Message:
    return Message(
        sender="You" if own else "Ann",
        text=f"Shared a video: {path.name}",
        id=message_id,
        from_me=own,
        attachment_id=attachment_id,
        attachment_kind=kind,
        attachment_size=path.stat().st_size,
    )


def _app(backend: _Backend) -> MessengerApp:
    app = MessengerApp(backend, demo=True, inline_audio_output="null")
    app.AUTO_REFRESH_SECONDS = 60.0
    return app


async def _until(pilot, predicate, timeout: float = 10.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause(0.05)
            await asyncio.sleep(0.01)


async def _open_media(app: MessengerApp, pilot, attachment_id: str, thread: str = "t1") -> None:
    await pilot.pause(0.1)
    await app._open_conversation(thread)
    key = media_cache_key(thread, attachment_id)
    await _until(pilot, lambda: key in app._media_state.media_ready and key in app._media_state.media_poster_images)
    await pilot.pause(0.15)


async def _open_media_at_top(app: MessengerApp, pilot, attachment_id: str) -> None:
    await pilot.pause(0.1)
    await app._open_conversation("t1")
    view = app.query_one("#conversation", ConversationView)
    # Wait for the initial layout and scroll-to-latest before scrolling up.
    await pilot.pause()
    view.release_anchor()
    view.scroll_to(y=0, animate=False)
    key = media_cache_key("t1", attachment_id)
    await _until(pilot, lambda: key in app._media_state.media_ready and key in app._media_state.media_poster_images)
    await pilot.pause(0.15)


def _select(app: MessengerApp, pilot, message_id: str, thread: str = "t1") -> None:
    app._selection_state.message_cursor_thread_id = thread
    app._selection_state.message_cursor_id = message_id
    app.query_one("#conversation", ConversationView).focus()
    app._controllers.messages._refresh_message_render(force=True)


def _children(player) -> list:
    result = []
    if player.reader is not None and player.reader.process is not None:
        result.append(player.reader.process)
    if player.audio is not None and player.audio.process is not None:
        result.append(player.audio.process)
    return result


def _rss_bytes(pid: int) -> int:
    try:
        status = Path(f"/proc/{pid}/status").read_text()
    except OSError:
        return 0
    for line in status.splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) * 1024
    return 0


def _playback_rss(player) -> int:
    return _rss_bytes(os.getpid()) + sum(
        _rss_bytes(process.pid) for process in _children(player)
    )


def _assert_reaped(player, children: list) -> None:
    assert all(process.poll() is not None for process in children)
    assert player.widget.allocated_image_ids == frozenset()
    if player.audio is not None and player.audio.directory is not None:
        assert not player.audio.directory.exists()


async def test_real_video_inline_frames_pause_resume_layout_and_escape(media_files):
    from test_video_shape import _assert_display_ratio

    path = media_files["main"]
    backend = _Backend([_message("v", "a", path)], {"a": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "a")
        message = app._current_messages[0]
        _select(app, pilot, "v")
        await pilot.pause(0.2)
        widget = app._controllers.messages._message_widget_for(message)
        poster_region = widget._image_widget.region
        message_region = widget.region
        scroll = app.query_one("#conversation").scroll_offset
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        await _until(pilot, lambda: player.widget.frames_displayed >= 3, timeout=8)
        assert player.widget.region.height <= poster_region.height
        expected_box = media_cell_box(
            (1280, 720), app._media_available_width(), SINGLE_MEDIA_MAX_HEIGHT
        )
        assert (player.widget.cell_width, player.widget.cell_height) == expected_box
        _assert_display_ratio(player, 1280, 720)
        assert player.widget.region.width == player.widget.cell_width  # not cropped
        assert widget.region == message_region
        assert app.query_one("#conversation").scroll_offset == scroll
        first_frame = player.widget.frame
        first_position = player.widget.frame_position
        await pilot.pause(0.35)
        assert player.widget.frame is not first_frame
        assert player.widget.frame_position != first_position
        assert abs(player.widget.frame_position - player.position()) <= 0.20

        await pilot.press("o")
        await pilot.pause(0.1)
        assert player.paused
        paused_position = player.position()
        paused_frame = player.widget.frame_position
        await pilot.pause(0.35)
        assert abs(player.position() - paused_position) < 0.20
        assert player.widget.frame_position == paused_frame
        assert player.hint_text.startswith("⏸")
        assert "o resume" in player.hint_text
        paused_displayed = player.widget.frames_displayed
        await pilot.press("o")
        await pilot.pause(0.3)
        assert not player.paused
        assert player.position() > paused_position
        await _until(
            pilot,
            lambda: (
                player.widget.frames_displayed > paused_displayed
                and player.widget.frame_position is not None
                and abs(player.widget.frame_position - player.position()) <= 0.20
            ),
            timeout=3,
        )

        composer = app.query_one("#composer", Input)
        composer.focus()
        await pilot.press("d", "r", "a", "f", "t")
        assert composer.value == "draft"
        app.query_one("#conversation", ConversationView).focus()
        children = _children(player)
        await pilot.press("escape")
        await _until(pilot, lambda: app._inline_player is None)
        assert app._selection_state.message_cursor_id == "v"
        assert widget._image_widget is not None
        _assert_reaped(player, children)
        await pilot.press("escape")
        assert app._selection_state.message_cursor_id is None


async def test_refresh_reaction_new_message_and_send_keep_same_player(media_files):
    path = media_files["main"]
    backend = _Backend([_message("v", "a", path)], {"a": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "a")
        _select(app, pilot, "v")
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        await _until(pilot, lambda: player.widget.frames_displayed >= 2)
        widget = player.message_widget
        position = player.position()
        await app._controllers.refresh._refresh_all(manual=True)
        backend.message_data["t1"].append(Message("Ann", "new message", id="new"))
        await backend.react("t1", "v", "❤")
        await app._load_messages("t1", preserve_scroll=True)
        await pilot.pause(0.2)
        assert app._inline_player is player
        assert widget._inline_widget is player.widget
        assert player.position() >= position
        composer = app.query_one("#composer", Input)
        composer.value = "hello during video"
        await app._controllers.send._send_current()
        await pilot.pause(0.2)
        assert backend.sent == ["hello during video"]
        assert app._inline_player is player
        children = _children(player)
        app._stop_inline()
        _assert_reaped(player, children)


async def test_natural_end_and_chat_switch_reap_children(media_files):
    short = media_files["no_audio"]
    backend = _Backend([_message("v", "a", short)], {"a": short})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "a")
        _select(app, pilot, "v")
        message_widget = app._controllers.messages._message_widget_for(app._current_messages[0])
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        await _until(pilot, lambda: player.reader is not None and player.reader.process is not None)
        children = _children(player)
        await _until(pilot, lambda: app._inline_player is None, timeout=5)
        assert app._selection_state.message_cursor_id == "v"
        assert message_widget._inline_widget is None
        assert message_widget._image_widget is not None
        _assert_reaped(player, children)

    path = media_files["main"]
    backend = _Backend([_message("v", "a", path)], {"a": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "a")
        _select(app, pilot, "v")
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        children = _children(player)
        await app._open_conversation("t2")
        assert app._inline_player is None
        _assert_reaped(player, children)


async def test_audio_natural_end_restores_poster_and_reaps_children(media_files):
    path = media_files["main"]
    backend = _Backend([_message("v", "a", path)], {"a": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "a")
        _select(app, pilot, "v")
        message_widget = app._controllers.messages._message_widget_for(app._current_messages[0])
        await app._play_video("t1", "v", path, False, start_position=11.0)
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        await _until(
            pilot,
            lambda: (
                player.reader is not None
                and player.reader.process is not None
                and player.audio is not None
                and player.audio.process is not None
            ),
        )
        children = _children(player)
        await _until(pilot, lambda: app._inline_player is None, timeout=6)
        assert message_widget._inline_widget is None
        assert message_widget._image_widget is not None
        _assert_reaped(player, children)


async def test_unsend_and_quit_reap_children(media_files):
    path = media_files["main"]
    backend = _Backend([_message("v", "a", path, own=True)], {"a": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "a")
        _select(app, pilot, "v")
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        children = _children(player)
        await backend.unsend("t1", "v")
        await app._controllers.refresh._refresh_all(manual=True)
        assert app._inline_player is None
        _assert_reaped(player, children)

    backend = _Backend([_message("v", "a", path)], {"a": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "a")
        _select(app, pilot, "v")
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        children = _children(player)
        await pilot.press("ctrl+q")
    assert app._inline_player is None
    _assert_reaped(player, children)


async def test_gif_loops_silently_and_starting_another_stops_first(media_files):
    gif = media_files["gif"]
    main = media_files["main"]
    backend = _Backend(
        [_message("g", "gif", gif, kind="image"), _message("v", "a", main)],
        {"gif": gif, "a": main},
    )
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "gif")
        await _until(pilot, lambda: media_cache_key("t1", "a") in app._media_state.media_ready)
        view = app.query_one("#conversation", ConversationView)
        view.release_anchor()
        view.scroll_to(y=0, animate=False)
        await pilot.pause(0.2)
        _select(app, pilot, "g")
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None, timeout=15)
        gif_player = app._inline_player
        assert gif_player.audio is None
        assert "-stream_loop" in gif_player.reader.args
        # Condition-based waits with generous upper bounds (no fixed pauses):
        # first frame displayed, then the loop point reached.
        await _until(pilot, lambda: gif_player.widget.frames_displayed > 0, timeout=15)
        displayed = gif_player.widget.frames_displayed
        await _until(
            pilot,
            lambda: gif_player.absolute_position() >= gif_player.duration + 0.2,
            timeout=15,
        )
        assert not gif_player.stopped
        assert not gif_player.stats.source_ended
        assert gif_player.widget.frames_displayed > displayed
        assert 0 <= gif_player.position() < gif_player.duration
        gif_children = _children(gif_player)
        await app._controllers.refresh._refresh_all(manual=True)
        assert app._inline_player is gif_player
        assert gif_player.message_widget._inline_widget is gif_player.widget
        _select(app, pilot, "v")
        app._controllers.scroll._scroll_to_message("v")  # Off-screen players are stopped.
        await pilot.pause(0.1)
        await pilot.press("o")
        await _until(
            pilot,
            lambda: app._inline_player is not gif_player and app._inline_player is not None,
            timeout=15,
        )
        assert gif_player.stopped
        _assert_reaped(gif_player, gif_children)
        app._stop_inline()


async def test_disk_cached_gif_waits_for_detection_before_inline_loop(media_files, monkeypatch):
    gif = media_files["gif"]
    cached = media_cache_path("t1", "gif")
    cached.write_bytes(gif.read_bytes())
    backend = _Backend([_message("g", "gif", gif)], {})
    detection_started = threading.Event()
    release_detection = threading.Event()

    def slow_detect(_data: bytes) -> str:
        detection_started.set()
        if not release_detection.wait(5):
            raise RuntimeError("test did not release media detection")
        return "gif"

    monkeypatch.setattr("m_tui.app.detect_media_kind", slow_detect)
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause(0.1)
        await app._open_conversation("t1")
        key = media_cache_key("t1", "gif")
        await _until(
            pilot,
            lambda: detection_started.is_set() and key in app._media_state.media_revalidating,
        )
        _select(app, pilot, "g")
        opening = asyncio.create_task(app._controllers.viewer._open_selected_media())
        try:
            await pilot.pause(0.2)
            waited_for_detection = not opening.done() and app._inline_player is None
        finally:
            release_detection.set()
        await opening
        assert waited_for_detection
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        assert player.loop
        assert player.audio is None
        app._stop_inline()


async def test_missing_mpv_is_silent_and_missing_ffmpeg_uses_old_error_path(media_files, monkeypatch):
    path = media_files["main"]
    monkeypatch.setattr("m_tui.app.mpv_available", lambda: False)
    backend = _Backend([_message("v", "a", path)], {"a": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "a")
        _select(app, pilot, "v")
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        assert player.audio is None
        await _until(pilot, lambda: player.widget.frames_displayed >= 1)
        status = app.query_one("#status", Static).content
        assert "silently" in str(status).lower()
        app._stop_inline()

    backend = _Backend([_message("v", "a", path)], {"a": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "a")
        monkeypatch.setattr("m_tui.app.ffmpeg_available", lambda: False)
        _select(app, pilot, "v")
        await pilot.press("o")
        await pilot.pause(0.1)
        assert app._inline_player is None
        assert "not installed" in str(app.query_one("#status", Static).content).lower()


async def test_rotated_and_no_audio_clips(media_files):
    rotated = media_files["rotated"]
    metadata = probe_video_metadata(rotated)
    assert metadata.rotation % 180 == 90
    assert metadata.height > metadata.width
    assert not metadata.has_audio
    backend = _Backend([_message("r", "r", rotated)], {"r": rotated})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "r")
        poster = app._media_state.media_poster_images[media_cache_key("t1", "r")]
        assert poster.height > poster.width
        _select(app, pilot, "r")
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        assert player.audio is None
        await _until(pilot, lambda: player.widget.frames_displayed >= 1)
        app._stop_inline()


async def test_halfblock_fallback_draws_at_about_eight_fps(media_files):
    path = media_files["main"]
    backend = _Backend([_message("v", "a", path)], {"a": path})
    app = _app(backend)
    app._kitty_graphics = False
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "a")
        _select(app, pilot, "v")
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        assert not player.widget.kitty
        await _until(pilot, lambda: player.widget.frames_displayed >= 3)
        first_frame = player.widget.frame
        first_count = player.widget.frames_displayed
        target_count = first_count + 8
        started = time.monotonic()
        await _until(
            pilot,
            lambda: player.widget.frames_displayed >= target_count,
            timeout=4,
        )
        fps = (target_count - first_count) / (time.monotonic() - started)
        print(f"HALFBLOCK_MEASUREMENT {fps:.3f} fps", flush=True)
        assert 3 <= fps <= 12
        assert player.widget.frame is not first_frame
        assert player.widget._halfcell_cache is not None
        app._stop_inline()


class _CaptureDriver:
    def __init__(self) -> None:
        self.writes: list[str] = []

    def write(self, value: str) -> None:
        self.writes.append(value)

    def flush(self) -> None:
        pass


class _CaptureApp:
    def __init__(self) -> None:
        self._driver = _CaptureDriver()
        self.callbacks = []

    def call_after_refresh(self, callback, *args):
        self.callbacks.append((callback, args))
        return True


def test_kitty_double_buffer_100_frames_delete_balance_and_raw_rgb():
    app = _CaptureApp()
    widget = InlineVideoWidget(app, cell_size=Size(2, 2), pixel_size=(20, 40), kitty=True)
    max_allocated = 0
    for index in range(100):
        frame = VideoFrame(index / 15, 2, 2, bytes([index % 256, 0, 0] * 4))
        widget.submit_frame(frame)
        list(widget._kitty_segments())
        callbacks, app.callbacks = app.callbacks, []
        for callback, args in callbacks:
            callback(*args)
        max_allocated = max(max_allocated, len(widget.allocated_image_ids))
        assert len(widget.allocated_image_ids) <= 2
    widget.cleanup()
    output = "".join(app._driver.writes)
    deletes = re.findall(r"\x1b_G([^;\x1b]*a=d[^;\x1b]*);", output)
    assert deletes
    assert all("d=I" in command and re.search(r"(?:^|,)i=\d+", command) for command in deletes)
    commands = []
    for match in re.finditer(r"\x1b_G([^;\x1b]*);", output):
        fields = dict(
            field.split("=", 1) for field in match.group(1).split(",") if "=" in field
        )
        commands.append(fields)
    transmitted_ids = [fields["i"] for fields in commands if fields.get("a") == "t"]
    deleted_ids = [fields["i"] for fields in commands if fields.get("a") == "d"]
    assert len(transmitted_ids) == 100
    assert len(deleted_ids) == len(transmitted_ids)
    assert set(deleted_ids) == set(transmitted_ids)
    payloads = 0
    for match in re.finditer(
        r"\x1b_G([^;\x1b]*);([A-Za-z0-9+/=]+)\x1b\\", output
    ):
        fields = dict(
            field.split("=", 1) for field in match.group(1).split(",") if "=" in field
        )
        if fields.get("a") != "t":
            continue
        assert fields.get("s") == "2"
        assert fields.get("v") == "2"
        raw = zlib.decompress(base64.b64decode(match.group(2)))
        assert len(raw) == int(fields["s"]) * int(fields["v"]) * 3
        payloads += 1
    assert payloads == 100
    assert "f=24" in output and "o=z" in output
    assert "f=100" not in output
    assert max_allocated <= 2
    assert widget.allocated_image_ids == frozenset()


def test_placeholder_line_contains_only_placeholder_and_diacritic_groups():
    from textual_image.renderable.tgp import _NUMBER_TO_DIACRITIC

    widget = InlineVideoWidget(
        _CaptureApp(), cell_size=Size(3, 2), pixel_size=(6, 4), kitty=True
    )
    line = widget._placeholder_line(0x12345678, 1)
    diacritics = {chr(value) for value in _NUMBER_TO_DIACRITIC}
    assert len(line) == 12
    for offset in range(0, len(line), 4):
        group = line[offset : offset + 4]
        assert ord(group[0]) == 0x10EEEE
        assert len(group[1:]) == 3
        assert set(group[1:]) <= diacritics
    widget.cleanup()


def test_media_argument_safety_and_audio_flags(media_files):
    path = media_files["main"]
    args = build_ffmpeg_args(path, 600, 320)
    assert args[0] == "ffmpeg"
    assert "-nostdin" in args
    assert args[args.index("-protocol_whitelist") + 1] == "file,pipe"
    assert "-re" in args
    assert args[-1] == "pipe:1"
    assert str(path) in args and os.path.isabs(str(path))
    audio = build_audio_mpv_args(path, path.parent / "m-tui-test.sock", audio_output="null")
    for flag in ("--no-video", "--no-config", "--load-scripts=no", "--ytdl=no", "--no-terminal"):
        assert flag in audio
    assert any(value.startswith("--input-ipc-server=") for value in audio)
    assert "--ao=null" in audio


async def test_modal_pause_resume_and_scrolled_out_stop(media_files):
    path = media_files["main"]
    messages = [_message("v", "a", path)] + [
        Message("Ann", f"line {index}", id=f"line-{index}") for index in range(35)
    ]
    backend = _Backend(messages, {"a": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media_at_top(app, pilot, "a")
        view = app.query_one("#conversation", ConversationView)
        _select(app, pilot, "v")
        view.release_anchor()
        view.scroll_to(y=0, animate=False)
        await pilot.pause(0.2)
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        view.release_anchor()
        view.scroll_to(y=0, animate=False)
        await pilot.pause(0.2)
        await _until(pilot, lambda: player.widget.frames_displayed >= 2)

        async def closed(_result) -> None:
            pass

        async def load_photo(_key: str) -> PILImage.Image:
            return PILImage.new("RGB", (20, 10))

        await app._push_modal(
            MediaViewer(
                kind="photo",
                item_key="synthetic",
                photo_loader=load_photo,
                cell_pixel_size=(10, 20),
            ),
            "t1",
            closed,
        )
        await _until(pilot, lambda: app._lifecycle.modal_depth == 1)
        assert player.paused
        await pilot.press("escape")
        await _until(pilot, lambda: app._lifecycle.modal_depth == 0)
        assert not player.paused

        message_widget = player.message_widget
        height_before = message_widget.region.height
        children = _children(player)
        view.scroll_to(y=view.max_scroll_y, animate=False)
        await _until(pilot, lambda: app._inline_player is None)
        assert player.stopped
        _assert_reaped(player, children)
        assert message_widget._inline_widget is None
        assert message_widget._image_widget is not None or message_widget._media_placeholder is not None
        assert "press o to play" in (message_widget._media_text or "")
        assert message_widget.region.height == height_before


async def test_scrolled_out_stop_restores_poster_and_o_restarts(media_files):
    path = media_files["main"]
    messages = [_message("v", "a", path)] + [
        Message("Ann", f"line {index}", id=f"line-{index}") for index in range(35)
    ]
    backend = _Backend(messages, {"a": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media_at_top(app, pilot, "a")
        view = app.query_one("#conversation", ConversationView)
        _select(app, pilot, "v")
        view.scroll_to(y=0, animate=False)
        await pilot.pause(0.2)
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        await _until(pilot, lambda: player.widget.frames_displayed >= 2)
        message_widget = player.message_widget
        height_before = message_widget.region.height

        viewport = view.scrollable_content_region
        distance = player.widget.region.bottom - viewport.y
        view.scroll_to(y=view.scroll_y + max(0, distance - 1), animate=False)
        await pilot.pause(0.3)
        assert app._inline_player is player
        assert not player.stopped

        children = _children(player)
        viewport = view.scrollable_content_region
        distance = player.widget.region.bottom - viewport.y
        view.scroll_to(y=view.scroll_y + max(0, distance), animate=False)
        await _until(pilot, lambda: app._inline_player is None)
        assert player.stopped
        _assert_reaped(player, children)
        assert message_widget._inline_widget is None
        assert message_widget._image_widget is not None
        assert message_widget._image_widget.is_mounted
        assert "press o to play" in (message_widget._media_text or "")
        assert message_widget.region.height == height_before

        view.scroll_to(y=0, animate=False)
        await pilot.pause(0.3)
        assert app._inline_player is None
        assert message_widget._image_widget is not None
        await pilot.press("o")
        await _until(
            pilot,
            lambda: app._inline_player is not None and app._inline_player is not player,
        )
        assert not app._inline_player.stopped
        app._stop_inline()


async def test_resize_restarts_at_same_position_with_new_size(media_files):
    path = media_files["main"]
    backend = _Backend([_message("v", "a", path)], {"a": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "a")
        _select(app, pilot, "v")
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        old_player = app._inline_player
        await _until(pilot, lambda: old_player.widget.frames_displayed >= 2)
        old_position = old_player.position()
        old_size = (old_player.widget.cell_width, old_player.widget.cell_height)
        old_children = _children(old_player)
        await pilot.resize_terminal(50, 24)
        await _until(
            pilot,
            lambda: app._inline_player is not None
            and app._inline_player is not old_player,
            timeout=8,
        )
        new_player = app._inline_player
        assert old_player.stopped
        _assert_reaped(old_player, old_children)
        assert abs(new_player.start_position - old_position) < 0.75
        new_size = (new_player.widget.cell_width, new_player.widget.cell_height)
        assert new_size != old_size, (old_size, new_size)
        app._stop_inline()


async def test_fullscreen_f_preserves_position_and_error_cleans_up(media_files, monkeypatch):
    path = media_files["main"]
    backend = _Backend([_message("v", "a", path)], {"a": path})
    app = _app(backend)
    captured: list[float] = []

    async def fake_fullscreen(thread_id, message_id, path, loop, *, start_position=0.0):
        captured.append(start_position)

    monkeypatch.setattr(app, "_play_video_fullscreen", fake_fullscreen)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "a")
        _select(app, pilot, "v")
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        await _until(pilot, lambda: player.position() > 0.25)
        expected = player.position()
        await pilot.press("f")
        await pilot.pause(0.1)
        assert captured and abs(captured[0] - expected) < 0.2
        assert app._inline_player is None

    args = build_mpv_args(path, loop=False, kitty_graphics=True, start_position=3.25)
    assert "--start=3.250" in args


async def test_decoder_error_stops_and_reaps(media_files):
    path = media_files["main"]
    backend = _Backend([_message("v", "a", path)], {"a": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "a")
        _select(app, pilot, "v")
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None, timeout=15)
        player = app._inline_player
        # Wait until the decoder (and the audio clock ahead of it) have
        # actually spawned, so _children captures every process before the
        # synthetic error is injected.
        await _until(
            pilot,
            lambda: player.reader is not None and player.reader.process is not None,
            timeout=15,
        )
        children = _children(player)
        assert children
        player.stats.error = "synthetic decoder failure"
        player._tick()
        assert player.stopped
        assert app._inline_player is None
        _assert_reaped(player, children)


@pytest.mark.skipif(os.name == "nt", reason="POSIX resource counters")
async def test_measurement_at_forced_wide_slot_uses_displayed_ratio(media_files, monkeypatch):
    path = media_files["main"]
    backend = _Backend([_message("v", "a", path)], {"a": path})
    app = _app(backend)
    app._kitty_graphics = True
    kitty_writes = 0
    async with app.run_test(size=(120, 40)) as pilot:
        original_write = app._driver.write

        def capture(value: str) -> None:
            nonlocal kitty_writes
            if "\x1b_G" in value:
                kitty_writes += 1
            original_write(value)

        monkeypatch.setattr(app._driver, "write", capture)
        await _open_media(app, pilot, "a")
        message = app._current_messages[0]
        widget = app._controllers.messages._message_widget_for(message)
        widget._image_widget.styles.width = 60
        widget._image_widget.styles.height = 16
        widget._image_widget.refresh(layout=True)
        await pilot.pause(0.2)
        # The 60x16 slot is wider than 16:9, so the player keeps the clip's
        # displayed ratio inside the reserved 16 rows.
        expected_box = media_cell_box(
            (1280, 720), app._media_available_width(), SINGLE_MEDIA_MAX_HEIGHT
        )
        _select(app, pilot, "v")
        import resource

        cpu_before = resource.getrusage(resource.RUSAGE_CHILDREN)
        started = time.monotonic()
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        assert (player.widget.cell_width, player.widget.cell_height) == expected_box
        await _until(pilot, lambda: player.widget.frames_displayed >= 5, timeout=8)
        rss_before = _playback_rss(player)
        await _until(pilot, lambda: player.widget.frames_displayed >= 100, timeout=12)
        rss_after = _playback_rss(player)
        measurements = player.measurements()
        assert player.frames.qsize() <= 2
        assert len(player.widget.allocated_image_ids) <= 2
        elapsed = time.monotonic() - started
        children = _children(player)
        app._stop_inline()
        _assert_reaped(player, children)
        cpu_after = resource.getrusage(resource.RUSAGE_CHILDREN)
        cpu_seconds = (
            (cpu_after.ru_utime - cpu_before.ru_utime)
            + (cpu_after.ru_stime - cpu_before.ru_stime)
        )
        report = {
            "cell_box": f"{expected_box[0]}x{expected_box[1]}",
            "pixel_box": [player.widget.pixel_width, player.widget.pixel_height],
            "elapsed_seconds": round(elapsed, 3),
            "achieved_fps": round(measurements["achieved_fps"], 3),
            "decoded_frames": measurements["decoded_frames"],
            "displayed_frames": measurements["displayed_frames"],
            "dropped_frames": measurements["dropped_frames"],
            "bytes_per_second": round(measurements["bytes_per_second"], 1),
            "cpu_seconds": round(cpu_seconds, 3),
            "cpu_percent": round(100 * cpu_seconds / elapsed, 1),
            "queue_capacity": player.frames.maxsize,
            "rss_before_bytes": rss_before,
            "rss_after_bytes": rss_after,
            "rss_growth_bytes": rss_after - rss_before,
            "terminal_ids_after_stop": len(player.widget.allocated_image_ids),
            "captured_kitty_writes": kitty_writes,
        }
        print("INLINE_MEASUREMENT " + json.dumps(report, sort_keys=True))
        assert measurements["displayed_frames"] >= 100
        assert measurements["bytes_per_second"] > 0
        assert player.frames.maxsize == 2
        assert rss_after - rss_before <= 32 * 1024 * 1024
        assert not player.widget.allocated_image_ids
        assert cpu_seconds >= 0


@pytest.mark.skipif(sys.platform != "linux", reason="Linux PR_SET_PDEATHSIG")
def test_children_die_with_parent():
    """The exec wrapper sets PR_SET_PDEATHSIG without preexec_fn."""
    program = (
        "import sys,time;"
        "from m_tui.inline_video import spawn_child;"
        "p=spawn_child([sys.executable,'-c','import time;time.sleep(60)']);"
        "print(p.pid,flush=True);time.sleep(60)"
    )
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    env["PYTHONPATH"] = str(Path(__file__).parents[1])
    parent = subprocess.Popen(
        [sys.executable, "-c", program],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=Path(__file__).parents[1],
    )
    child_pid: int | None = None
    try:
        assert parent.stdout is not None
        child_pid = int(parent.stdout.readline().strip())
        parent.kill()
        parent.wait(timeout=3)
        deadline = time.monotonic() + 3
        alive = True
        while time.monotonic() < deadline:
            stat = Path(f"/proc/{child_pid}/stat")
            if not stat.exists():
                alive = False
                break
            # A zombie is also dead; init reaps it shortly afterward.
            if stat.read_text().split()[2] == "Z":
                alive = False
                break
            time.sleep(0.05)
        assert not alive, f"child {child_pid} survived its parent"
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=3)
        if child_pid is not None:
            try:
                os.kill(child_pid, 9)
            except ProcessLookupError:
                pass


# ----------------------------------------------------------------------
# Video seeking tests (InlineVideoController.seek_to)
# ----------------------------------------------------------------------


@pytest.fixture(scope="module")
def seek_video_files(tmp_path_factory) -> dict[str, Path]:
    """Color-changing video for frame-content seek verification."""
    root = tmp_path_factory.mktemp("seek-video")
    colors = [
        "red", "green", "blue", "yellow", "cyan",
        "magenta", "white", "black", "orange", "purple",
    ]
    clips = []
    for i, color in enumerate(colors):
        clip = root / f"clip_{i}.mp4"
        _run_media([
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color={color}:duration=1:size=64x48:rate=5",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            str(clip),
        ])
        clips.append(clip)
    concat_list = root / "concat.txt"
    concat_list.write_text("".join(f"file '{c}'\n" for c in clips))
    color_video = root / "colors.mp4"
    _run_media([
        "ffmpeg", "-y", "-v", "error",
        "-f", "concat", "-safe", "0", "-i", str(concat_list),
        "-c", "copy", str(color_video),
    ])
    # A/V video for sync seeking.
    av_video = root / "av.mp4"
    _run_media([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=duration=12:size=320x240:rate=15",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", str(av_video),
    ])
    return {"colors": color_video, "av": av_video}


def _frame_color(frame) -> str:
    """Classify a VideoFrame's dominant color."""
    rgb = frame.rgb
    n = len(rgb) // 3
    if n == 0:
        return "unknown"
    r = sum(rgb[0::3]) // n
    g = sum(rgb[1::3]) // n
    b = sum(rgb[2::3]) // n
    if r > 150 and g < 100 and b < 100:
        return "red"
    if g > 100 and r < 100 and b < 100:
        return "green"
    if b > 150 and r < 100 and g < 100:
        return "blue"
    if r > 150 and g > 150 and b < 100:
        return "yellow"
    if g > 150 and b > 150 and r < 100:
        return "cyan"
    if r > 150 and b > 150 and g < 100:
        return "magenta"
    if r > 200 and g > 200 and b > 200:
        return "white"
    if r < 60 and g < 60 and b < 60:
        return "black"
    if r > 200 and g > 100 and g < 200 and b < 50:
        return "orange"
    if r > 100 and g < 100 and b > 100:
        return "purple"
    return f"unknown({r},{g},{b})"


async def test_video_seek_forward_and_backward(seek_video_files):
    """Seek forward then backward; frame content proves the target."""
    path = seek_video_files["colors"]
    backend = _Backend([_message("v", "a", path)], {"a": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "a")
        _select(app, pilot, "v")
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        assert player.seekable
        await _until(pilot, lambda: player.widget.frames_displayed >= 2, timeout=8)

        # Seek forward to ~5s (should be cyan, the 5th second, 0-indexed 4).
        player.seek_to(4.5)
        await _until(
            pilot,
            lambda: (
                player.widget.frame is not None
                and 4.0 <= player.widget.frame.position <= 5.5
            ),
            timeout=5,
        )
        color = _frame_color(player.widget.frame)
        assert color == "cyan", f"expected cyan at 4.5s, got {color}"

        # Seek backward to ~1s (should be green, the 2nd second).
        player.seek_to(1.5)
        await _until(
            pilot,
            lambda: (
                player.widget.frame is not None
                and 1.0 <= player.widget.frame.position <= 2.5
            ),
            timeout=5,
        )
        color = _frame_color(player.widget.frame)
        assert color == "green", f"expected green at 1.5s, got {color}"
        app._stop_inline()


async def test_video_seek_while_paused_shows_target_frame(seek_video_files):
    """Paused seek shows the frame at the target without resuming."""
    path = seek_video_files["colors"]
    backend = _Backend([_message("v", "a", path)], {"a": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "a")
        _select(app, pilot, "v")
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        await _until(pilot, lambda: player.widget.frames_displayed >= 2, timeout=8)

        # Pause, then seek to ~7s (white, 0-indexed 6).
        await pilot.press("o")
        await _until(pilot, lambda: player.paused)
        player.seek_to(6.5)
        await _until(
            pilot,
            lambda: (
                player.widget.frame is not None
                and 6.0 <= player.widget.frame.position <= 7.5
            ),
            timeout=5,
        )
        assert player.paused, "seek while paused must stay paused"
        color = _frame_color(player.widget.frame)
        assert color == "white", f"expected white at 6.5s, got {color}"

        # Position stays put while paused.
        pos1 = player.position()
        await pilot.pause(0.3)
        assert abs(player.position() - pos1) < 0.1
        app._stop_inline()


async def test_video_rapid_seeks_no_process_pileup(seek_video_files):
    """20 rapid seeks: only the newest counts, all old processes reaped."""
    path = seek_video_files["colors"]
    backend = _Backend([_message("v", "a", path)], {"a": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "a")
        _select(app, pilot, "v")
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        await _until(pilot, lambda: player.widget.frames_displayed >= 2, timeout=8)

        # Track all reader processes spawned during the rapid seeks.
        all_processes = []
        original_restart = player._restart_reader

        def tracking_restart(target):
            if player.reader is not None and player.reader.process is not None:
                all_processes.append(player.reader.process)
            return original_restart(target)

        player._restart_reader = tracking_restart

        # 20 rapid seeks.
        for i in range(20):
            player.seek_to(float(i % 10) + 0.5)
            await pilot.pause(0.02)

        # Wait for the final seek to settle and the reader to restart.
        await _until(
            pilot,
            lambda: player._pending_seek_target is None,
            timeout=5,
        )
        await pilot.pause(0.5)

        # The final target was 9.5 (i=19, 19%10=9, +0.5).
        # Wait for a frame near the final target.
        await _until(
            pilot,
            lambda: (
                player.widget.frame is not None
                and player.widget.frame.position >= 8.0
            ),
            timeout=5,
        )

        # Every old process must be reaped.
        if player.reader is not None and player.reader.process is not None:
            all_processes.append(player.reader.process)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if all(p.poll() is not None for p in all_processes):
                break
            await pilot.pause(0.1)
        alive = [p for p in all_processes if p.poll() is None]
        assert not alive, f"{len(alive)} ffmpeg processes still alive after rapid seeks"

        # Only a bounded number of restarts happened (coalescing).
        assert len(all_processes) <= 5, (
            f"too many reader restarts: {len(all_processes)}"
        )
        app._stop_inline()


async def test_video_seek_with_audio_stays_in_sync(seek_video_files):
    """Seeking an A/V video keeps audio and picture near each other."""
    path = seek_video_files["av"]
    backend = _Backend([_message("v", "a", path)], {"a": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "a")
        _select(app, pilot, "v")
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        await _until(pilot, lambda: player.widget.frames_displayed >= 2, timeout=8)
        await _until(pilot, lambda: player.audio is not None and player.audio.ready, timeout=5)

        # Seek to 8 seconds.
        player.seek_to(8.0)
        await _until(
            pilot,
            lambda: abs(player.position() - 8.0) < 1.5,
            timeout=5,
        )
        # Give the reader a moment to produce frames at the new position.
        await _until(
            pilot,
            lambda: (
                player.widget.frame is not None
                and abs(player.widget.frame.position - player.position()) <= 0.5
            ),
            timeout=5,
        )
        # Audio clock and displayed frame are within tolerance.
        frame_pos = player.widget.frame.position
        clock_pos = player.position()
        assert abs(frame_pos - clock_pos) <= 0.5, (
            f"A/V desync: frame at {frame_pos}, clock at {clock_pos}"
        )
        app._stop_inline()


async def test_video_seek_without_audio(seek_video_files):
    """Seeking a no-audio video works (monotonic clock path)."""
    path = seek_video_files["colors"]
    backend = _Backend([_message("v", "a", path)], {"a": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "a")
        _select(app, pilot, "v")
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        assert player.audio is None  # color video has no audio track
        await _until(pilot, lambda: player.widget.frames_displayed >= 2, timeout=8)

        player.seek_to(3.5)
        await _until(
            pilot,
            lambda: (
                player.widget.frame is not None
                and 3.0 <= player.widget.frame.position <= 4.5
            ),
            timeout=5,
        )
        color = _frame_color(player.widget.frame)
        assert color == "yellow", f"expected yellow at 3.5s, got {color}"
        app._stop_inline()


async def test_gif_seek_is_noop(seek_video_files, media_files):
    """GIFs are not seekable; seek_to is a no-op."""
    gif = media_files["gif"]
    backend = _Backend([_message("g", "gif", gif, kind="image")], {"gif": gif})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "gif")
        _select(app, pilot, "g")
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        assert not player.seekable
        pos_before = player.position()
        result = player.seek_to(0.5)
        # No-op: position unchanged (within interpolation tolerance).
        assert abs(result - pos_before) < 0.5
        assert abs(player.position() - pos_before) < 0.5
        app._stop_inline()


# ----------------------------------------------------------------------
# Review round 2: presentation-clock regressions on the inline controller
# ----------------------------------------------------------------------


async def test_paused_seek_quick_resume_runs_from_target_no_audio(seek_video_files):
    """Controller without an audio clock: seek while paused, then resume
    inside the 0.1 s settle window (before any preview frame arrived) must
    run from the target with frames flowing — not fall back to the
    pre-pause position."""
    path = seek_video_files["colors"]
    backend = _Backend([_message("v", "a", path)], {"a": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "a")
        _select(app, pilot, "v")
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None, timeout=15)
        player = app._inline_player
        assert player.audio is None  # color video has no audio track
        await _until(pilot, lambda: player.position() > 0.3, timeout=10)
        player.pause()
        await pilot.pause(0.1)
        assert player.paused
        base = player.position()

        # Back-to-back calls: resume lands within the settle window and
        # before the seek preview frame could arrive.
        player.seek_to(base + 5.0)
        player.resume()
        assert not player.paused

        # The clock must sit at the target immediately after resume; the old
        # code fell back to the pre-pause position and only caught up in real
        # time (frames from the target were held back as "future" meanwhile).
        await pilot.pause(0.3)
        assert player.position() >= base + 4.8
        shown = player.widget.frames_displayed
        await _until(pilot, lambda: player.widget.frames_displayed > shown, timeout=10)
        frame = player.widget.frame
        assert frame is not None
        assert frame.position >= base + 4.5  # frames flow from the target
        app._stop_inline()


async def test_paused_seek_quick_resume_runs_from_target_with_audio(seek_video_files):
    """Same scenario with a live audio clock: the paused seek moves the
    audio clock immediately and resume must keep playing from the target."""
    path = seek_video_files["av"]
    backend = _Backend([_message("v", "a", path)], {"a": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "a")
        _select(app, pilot, "v")
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None, timeout=15)
        player = app._inline_player
        await _until(
            pilot, lambda: player.audio is not None and player.audio.ready, timeout=15
        )
        await _until(pilot, lambda: player.position() > 0.3, timeout=10)
        player.pause()
        await pilot.pause(0.1)
        assert player.paused
        base = player.position()

        player.seek_to(base + 5.0)
        player.resume()
        assert not player.paused

        # The audio clock moved to the target immediately on the paused seek;
        # resume must keep the position there (no fall-back, no jump).
        await pilot.pause(0.3)
        assert player.position() >= base + 4.8
        shown = player.widget.frames_displayed
        await _until(pilot, lambda: player.widget.frames_displayed > shown, timeout=10)
        frame = player.widget.frame
        assert frame is not None
        assert frame.position >= base + 4.5
        app._stop_inline()


async def test_audio_error_mid_playback_continues_silently(seek_video_files):
    """Controller: when the audio IPC dies mid-playback (error + ended, the
    signature AudioClock._run sets), playback must continue silently from
    about the last audio position — not stop or jump to the end — and the
    orphaned mpv must be reaped off the UI thread."""
    path = seek_video_files["av"]
    backend = _Backend([_message("v", "a", path)], {"a": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_media(app, pilot, "a")
        _select(app, pilot, "v")
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None, timeout=15)
        player = app._inline_player
        await _until(
            pilot, lambda: player.audio is not None and player.audio.ready, timeout=15
        )
        await _until(pilot, lambda: player.position() > 0.5, timeout=10)
        audio = player.audio
        error_at = player.position()

        # Synthetic IPC death, matching AudioClock._run's failure signature.
        with audio._lock:
            audio._error = "synthetic ipc failure"
            audio._ended = True

        # Playback continues from about the error position.
        await _until(pilot, lambda: player.position() > error_at + 0.3, timeout=10)
        await _until(pilot, lambda: player.audio is None, timeout=10)  # retired
        assert not player.stopped
        assert player.position() < 12.0  # no jump to the end
        shown = player.widget.frames_displayed
        await _until(pilot, lambda: player.widget.frames_displayed > shown, timeout=10)
        # The orphaned mpv process is reaped by the retire thread.
        await _until(
            pilot,
            lambda: audio.process is not None and audio.process.poll() is not None,
            timeout=10,
        )
        app._stop_inline()
