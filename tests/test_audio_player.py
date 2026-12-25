"""Inline audio player: real mpv playback with a null audio output.

Generates tiny opus/m4a/mp3 files with ffmpeg and drives the real player
(the conftest sets M_TUI_INLINE_AUDIO_OUTPUT=null, so nothing is audible).
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from m_tui.app import ConversationView, MessengerApp
from m_tui.media import media_cache_key
from m_tui.models import Conversation, Message

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None
    or shutil.which("ffprobe") is None
    or shutil.which("mpv") is None,
    reason="ffmpeg/ffprobe/mpv not installed",
)


def _run_media(args: list[str]) -> None:
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    subprocess.run(args, check=True, capture_output=True, timeout=120, env=env)


@pytest.fixture(scope="module")
def audio_files(tmp_path_factory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("audio-player")
    files = {
        "opus": root / "voice.opus",
        "m4a": root / "voice.m4a",
        "mp3": root / "voice.mp3",
        "short": root / "short.opus",
        "long": root / "long.opus",
        "video": root / "clip.mp4",
    }
    _run_media([
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
        "sine=frequency=440:duration=3", "-c:a", "libopus", str(files["opus"]),
    ])
    _run_media([
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
        "sine=frequency=440:duration=3", "-c:a", "aac", str(files["m4a"]),
    ])
    _run_media([
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
        "sine=frequency=440:duration=3", "-c:a", "libmp3lame", str(files["mp3"]),
    ])
    _run_media([
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
        "sine=frequency=440:duration=1", "-c:a", "libopus", str(files["short"]),
    ])
    _run_media([
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
        "sine=frequency=440:duration=12", "-c:a", "libopus", str(files["long"]),
    ])
    _run_media([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc=s=320x240:r=10:d=3",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", str(files["video"]),
    ])
    return files


class _Backend:
    def __init__(self, messages: list[Message], attachments: dict[str, Path]) -> None:
        self.message_data = {"t1": list(messages), "t2": [Message("Bob", "other", id="other")]}
        self.attachments = attachments
        self.downloads: list[str] = []

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def conversations(self) -> list[Conversation]:
        return [Conversation("t1", "One", ""), Conversation("t2", "Two", "")]

    async def messages(self, thread_id: str) -> list[Message]:
        return list(self.message_data.get(thread_id, []))

    async def download(self, thread_id: str, attachment_id: str, path: str) -> None:
        self.downloads.append(attachment_id)
        shutil.copyfile(self.attachments[attachment_id], path)

    async def send(self, thread_id: str, text: str) -> None:
        pass

    async def reply(self, thread_id: str, message_id: str, text: str) -> None:
        pass

    async def react(self, thread_id: str, message_id: str, emoji: str) -> None:
        pass

    async def unsend(self, thread_id: str, message_id: str) -> None:
        pass

    async def send_attachment(self, thread_id: str, path: str, *, image: bool) -> None:
        pass


def _audio(message_id: str, attachment_id: str, name: str = "audio.opus") -> Message:
    return Message(
        sender="Ann",
        text=f"Shared a file: {name}",
        id=message_id,
        attachment_id=attachment_id,
        attachment_kind="audio",
    )


def _video(message_id: str, attachment_id: str) -> Message:
    return Message(
        sender="Ann",
        text=f"Shared a file: {attachment_id}.mp4",
        id=message_id,
        attachment_id=attachment_id,
        attachment_kind="video",
    )


def _app(backend: _Backend) -> MessengerApp:
    app = MessengerApp(backend, demo=True, inline_audio_output="null")
    app.AUTO_REFRESH_SECONDS = 60.0
    return app


async def _until(pilot, predicate, timeout: float = 15.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause(0.05)
            await asyncio.sleep(0.01)


async def _open_audio(app: MessengerApp, pilot, attachment_id: str, thread: str = "t1") -> str:
    """Open the chat and wait until the audio is downloaded and probed."""
    await pilot.pause(0.1)
    await app._open_conversation(thread)
    key = media_cache_key(thread, attachment_id)
    await _until(pilot, lambda: key in app._media_state.media_ready and key in app._media_state.media_duration)
    await pilot.pause(0.1)
    return key


def _select(app: MessengerApp, message_id: str, attachment_id: str) -> None:
    app._handle_message_click((message_id, attachment_id, 0), 0)


def _row_text(app: MessengerApp, message_id: str, attachment_id: str) -> str:
    widget = app._resources._message_widgets[(message_id, attachment_id, 0)]
    if widget._seek_bar_visible:
        assert widget._seek_bar is not None
        return widget._seek_bar.render().plain.rstrip()
    hint = widget._hint_widget
    assert hint is not None
    return hint.content.plain


def _reaped(player) -> bool:
    process = player.clock.process
    return process is None or process.poll() is not None


async def test_idle_row_shows_label_duration_and_hint(tmp_path, audio_files) -> None:
    messages = [_audio("a1", "opus", "audio.opus")]
    backend = _Backend(messages, {"opus": audio_files["opus"]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_audio(app, pilot, "opus")
        row = _row_text(app, "a1", "opus")
        assert row.startswith("\u25b6 Voice message")
        assert "0:03" in row
        assert "o plays, F5 saves" in row
        assert "Shared a file:" not in row


async def test_real_name_used_when_not_generic(tmp_path, audio_files) -> None:
    messages = [_audio("a1", "m4a", "standup-notes.m4a")]
    backend = _Backend(messages, {"m4a": audio_files["m4a"]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_audio(app, pilot, "m4a")
        row = _row_text(app, "a1", "m4a")
        assert "standup-notes.m4a" in row
        # An audio-only m4a must not be detected as a video.
        key = media_cache_key("t1", "m4a")
        assert app._media_state.media_detected.get(key) == "audio"


async def test_play_pause_resume_and_no_repaint_while_paused(tmp_path, audio_files) -> None:
    messages = [_audio("a1", "opus")]
    backend = _Backend(messages, {"opus": audio_files["opus"]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_audio(app, pilot, "opus")
        _select(app, "a1", "opus")
        await pilot.pause(0.1)
        await app._controllers.viewer._open_selected_media()
        await _until(pilot, lambda: app._resources._audio_player is not None)
        player = app._resources._audio_player
        await _until(pilot, lambda: player.position() > 0)
        assert not player.paused
        assert app._audio_timer is not None
        assert _row_text(app, "a1", "opus").startswith("\u23f8")

        # Pause: position kept, timer stopped, no repaints.
        await app._controllers.viewer._open_selected_media()
        await _until(pilot, lambda: player.paused)
        assert app._audio_timer is None
        paused_row = _row_text(app, "a1", "opus")
        assert paused_row.startswith("\u25b6")
        assert " / 0:03" in paused_row
        position_at_pause = player.position()
        await pilot.pause(0.5)
        assert _row_text(app, "a1", "opus") == paused_row
        assert abs(player.position() - position_at_pause) < 0.05

        # Resume.
        await app._controllers.viewer._open_selected_media()
        await _until(pilot, lambda: not player.paused)
        assert app._audio_timer is not None
        await _until(pilot, lambda: player.position() > position_at_pause)


async def test_left_right_seek_five_seconds(tmp_path, audio_files) -> None:
    messages = [_audio("a1", "long")]
    backend = _Backend(messages, {"long": audio_files["long"]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_audio(app, pilot, "long")
        _select(app, "a1", "long")
        await pilot.pause(0.1)
        await app._controllers.viewer._open_selected_media()
        await _until(pilot, lambda: app._resources._audio_player is not None)
        player = app._resources._audio_player
        await _until(pilot, lambda: player.position() > 0.2)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        before = player.position()
        await pilot.press("right")
        await pilot.pause(0.2)
        after_right = player.position()
        assert after_right - before >= 4.0  # ~+5 s (minus poll drift)
        await pilot.press("left")
        await pilot.pause(0.2)
        after_left = player.position()
        assert after_left < after_right - 4.0
        # Seeking back before the start clamps at 0.
        await pilot.press("left")
        await pilot.press("left")
        await pilot.pause(0.2)
        assert player.position() >= 0.0


async def test_escape_stops_and_reaps_but_keeps_selection(tmp_path, audio_files) -> None:
    messages = [_audio("a1", "opus")]
    backend = _Backend(messages, {"opus": audio_files["opus"]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_audio(app, pilot, "opus")
        _select(app, "a1", "opus")
        await pilot.pause(0.1)
        await app._controllers.viewer._open_selected_media()
        await _until(pilot, lambda: app._resources._audio_player is not None)
        player = app._resources._audio_player
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await pilot.press("escape")
        await _until(pilot, lambda: app._resources._audio_player is None)
        assert _reaped(player)
        assert app._selection_state.message_cursor_id == "a1"  # selection preserved
        assert _row_text(app, "a1", "opus").startswith("\u25b6")


async def test_end_of_audio_returns_to_start_state(tmp_path, audio_files) -> None:
    messages = [_audio("a1", "short")]
    backend = _Backend(messages, {"short": audio_files["short"]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_audio(app, pilot, "short")
        _select(app, "a1", "short")
        await pilot.pause(0.1)
        await app._controllers.viewer._open_selected_media()
        await _until(pilot, lambda: app._resources._audio_player is not None)
        player = app._resources._audio_player
        await _until(pilot, lambda: app._resources._audio_player is None, timeout=10.0)
        assert _reaped(player)
        row = _row_text(app, "a1", "short")
        assert row.startswith("\u25b6")
        assert "o plays, F5 saves" in row


async def test_one_player_at_a_time_both_ways(tmp_path, audio_files) -> None:
    messages = [_audio("a1", "opus"), _video("v1", "video")]
    backend = _Backend(messages, {"opus": audio_files["opus"], "video": audio_files["video"]})
    app = _app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open_audio(app, pilot, "opus")
        key_video = media_cache_key("t1", "video")
        await _until(pilot, lambda: key_video in app._media_state.media_ready)

        # Audio first, then video: starting the video stops the audio.
        _select(app, "a1", "opus")
        await pilot.pause(0.1)
        await app._controllers.viewer._open_selected_media()
        await _until(pilot, lambda: app._resources._audio_player is not None)
        audio_player = app._resources._audio_player
        _select(app, "v1", "video")
        await pilot.pause(0.1)
        await app._controllers.viewer._open_selected_media()
        await _until(pilot, lambda: app._inline_player is not None)
        assert app._resources._audio_player is None
        assert _reaped(audio_player)

        # Video first, then audio: starting audio stops the video.
        video_player = app._inline_player
        _select(app, "a1", "opus")
        await pilot.pause(0.1)
        await app._controllers.viewer._open_selected_media()
        await _until(pilot, lambda: app._resources._audio_player is not None)
        assert app._inline_player is None
        assert video_player.stopped


async def test_scroll_away_stops_and_reaps(tmp_path, audio_files) -> None:
    # Fillers first so the audio message is visible (and wanted) when the
    # chat opens pinned at the bottom; scrolling to the top then moves it
    # completely off screen.
    messages = [
        Message("Ann", f"filler {i}", id=f"f{i}") for i in range(60)
    ] + [_audio("a1", "opus")]
    backend = _Backend(messages, {"opus": audio_files["opus"]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_audio(app, pilot, "opus")
        _select(app, "a1", "opus")
        await pilot.pause(0.1)
        await app._controllers.viewer._open_selected_media()
        await _until(pilot, lambda: app._resources._audio_player is not None)
        player = app._resources._audio_player
        view = app.query_one("#conversation", ConversationView)
        view.release_anchor()
        view.scroll_to(y=0, animate=False, immediate=True)
        await _until(pilot, lambda: app._resources._audio_player is None)
        assert _reaped(player)


async def test_chat_switch_reaps_the_child(tmp_path, audio_files) -> None:
    messages = [_audio("a1", "opus")]
    backend = _Backend(messages, {"opus": audio_files["opus"]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_audio(app, pilot, "opus")
        _select(app, "a1", "opus")
        await pilot.pause(0.1)
        await app._controllers.viewer._open_selected_media()
        await _until(pilot, lambda: app._resources._audio_player is not None)
        player = app._resources._audio_player
        await app._open_conversation("t2")
        await _until(pilot, lambda: app._resources._audio_player is None)
        assert _reaped(player)


async def test_quit_reaps_the_child(tmp_path, audio_files) -> None:
    messages = [_audio("a1", "opus")]
    backend = _Backend(messages, {"opus": audio_files["opus"]})
    app = _app(backend)
    process = None
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_audio(app, pilot, "opus")
        _select(app, "a1", "opus")
        await pilot.pause(0.1)
        await app._controllers.viewer._open_selected_media()
        await _until(pilot, lambda: app._resources._audio_player is not None)
        process = app._resources._audio_player.clock.process
    assert process is not None
    assert process.poll() is not None  # reaped on quit


async def test_missing_mpv_shows_message_and_f5_still_works(
    tmp_path, audio_files, monkeypatch
) -> None:
    messages = [_audio("a1", "opus")]
    backend = _Backend(messages, {"opus": audio_files["opus"]})
    app = _app(backend)
    monkeypatch.setattr("m_tui.app.mpv_available", lambda: False)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open_audio(app, pilot, "opus")
        _select(app, "a1", "opus")
        await pilot.pause(0.1)
        await app._controllers.viewer._open_selected_media()
        await pilot.pause(0.2)
        assert app._resources._audio_player is None
        from textual.widgets import Static

        status_text = ""
        for widget in app.query(Static):
            content = getattr(widget, "content", None)
            if content is not None and "mpv" in getattr(content, "plain", ""):
                status_text = content.plain
        assert "mpv" in status_text
        # F5 still opens the save dialog.
        await app.action_save_attachment()
        await _until(pilot, lambda: app._lifecycle.modal_depth > 0)
