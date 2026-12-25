"""Tests for exact seeking: AudioClock stale time-pos fix, seek_to on
AudioClock/AudioPlayer/InlineVideoController, and real-media video seeking.

Includes a fake mpv IPC server that reproduces the stale time-pos bug
(after a backwards seek, mpv keeps reporting the old higher position).
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from m_tui.inline_video import AudioClock, InlineVideoController
from m_tui.audio_player import AudioPlayer
from m_tui.media import VideoMetadata, probe_video_metadata

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe not installed",
)


def _run_media(args: list[str]) -> None:
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    subprocess.run(args, check=True, capture_output=True, timeout=120, env=env)


# ----------------------------------------------------------------------
# AudioClock unit tests: stale time-pos handling in _set_position
# ----------------------------------------------------------------------


def _make_clock(duration: float = 100.0, position: float = 0.0) -> AudioClock:
    """Create an AudioClock with simulated ready/playing state."""
    clock = AudioClock(Path("/tmp/fake-audio.opus"), duration=duration)
    clock._ready.set()
    with clock._lock:
        clock._position = position
        clock._updated = time.monotonic()
    return clock


def _simulate_seek_sent(clock: AudioClock, target: float) -> None:
    """Simulate the IPC thread having sent the seek to mpv."""
    with clock._lock:
        clock._latest_seek = None  # consumed by the IPC thread
        clock._pending_seek_target = target
        clock._pending_seek_time = time.monotonic()


class TestAudioClockSeekTo:
    def test_seek_to_clamps_at_zero(self) -> None:
        clock = _make_clock(duration=100.0, position=50.0)
        assert clock.seek_to(-10.0) == 0.0

    def test_seek_to_clamps_before_end(self) -> None:
        clock = _make_clock(duration=100.0, position=50.0)
        target = clock.seek_to(200.0)
        assert target == pytest.approx(99.95, abs=0.01)

    def test_seek_to_updates_local_position_immediately(self) -> None:
        clock = _make_clock(duration=100.0, position=50.0)
        clock.seek_to(10.0)
        # Local clock moved immediately (plus tiny interpolation).
        assert clock.position() < 11.0

    def test_seek_delta_still_works(self) -> None:
        clock = _make_clock(duration=100.0, position=50.0)
        target = clock.seek(5.0)
        assert target == pytest.approx(55.0, abs=0.1)
        target = clock.seek(-100.0)
        assert target == 0.0

    def test_seek_while_paused_stays_paused(self) -> None:
        clock = _make_clock(duration=100.0, position=50.0)
        with clock._lock:
            clock._paused = True
        clock.seek_to(10.0)
        with clock._lock:
            assert clock._paused
        # No interpolation while paused.
        assert clock.position() == pytest.approx(10.0, abs=0.01)

    def test_seek_after_end_does_not_crash(self) -> None:
        clock = _make_clock(duration=100.0, position=100.0)
        with clock._lock:
            clock._ended = True
        target = clock.seek_to(50.0)
        assert target == pytest.approx(50.0, abs=0.01)
        with clock._lock:
            assert clock._ended  # mpv has exited: a seek cannot revive it

    def test_seek_to_end_stays_ended(self) -> None:
        clock = _make_clock(duration=100.0, position=100.0)
        with clock._lock:
            clock._ended = True
        # Seeking to/after the end keeps the ended flag.
        clock.seek_to(99.99)
        with clock._lock:
            assert clock._ended


class TestStaleTimePosBug:
    """After a backwards seek, mpv may report the old higher time-pos.

    The fix: tag seeks with a generation; ignore reports until mpv
    confirms the target (within tolerance) or a timeout expires.
    """

    def test_backwards_seek_ignores_stale_higher_reports(self) -> None:
        clock = _make_clock(duration=100.0, position=50.0)
        # Let the clock run forward a bit.
        with clock._lock:
            clock._updated = time.monotonic() - 5.0  # 5s of playback

        # User seeks backwards to 10s.
        target = clock.seek_to(10.0)
        assert target == pytest.approx(10.0, abs=0.01)
        _simulate_seek_sent(clock, target)

        # mpv still reports the OLD position (the bug).  These must be
        # ignored — the clock must not jump back up to 50+.
        for stale in (55.0, 54.0, 53.5, 52.0):
            clock._set_position(stale)
            pos = clock.position()
            assert pos < 15.0, f"clock jumped to {pos} on stale report {stale}"

        # mpv confirms the seek with a report near the target.
        clock._set_position(10.3)
        with clock._lock:
            assert clock._pending_seek_target is None
        assert clock.position() == pytest.approx(10.3, abs=1.0)

        # Normal forward progress resumes from the new position.
        time.sleep(0.05)
        clock._set_position(10.5)
        assert clock.position() >= 10.5

    def test_forward_seek_ignores_stale_lower_reports(self) -> None:
        clock = _make_clock(duration=100.0, position=10.0)
        target = clock.seek_to(80.0)
        _simulate_seek_sent(clock, target)

        # mpv still reports the OLD lower position.
        for stale in (10.5, 11.0, 12.0):
            clock._set_position(stale)
            pos = clock.position()
            assert pos > 75.0, f"clock dropped to {pos} on stale report {stale}"

        # mpv confirms.
        clock._set_position(80.2)
        with clock._lock:
            assert clock._pending_seek_target is None
        assert clock.position() == pytest.approx(80.2, abs=1.0)

    def test_seek_timeout_accepts_reports(self) -> None:
        clock = _make_clock(duration=100.0, position=50.0)
        target = clock.seek_to(10.0)
        _simulate_seek_sent(clock, target)
        # Backdate the pending seek beyond the 2s timeout.
        with clock._lock:
            clock._pending_seek_time = time.monotonic() - 3.0

        # After timeout, reports are accepted again.
        clock._set_position(10.5)
        with clock._lock:
            assert clock._pending_seek_target is None

    def test_rapid_seeks_coalesce_to_newest(self) -> None:
        clock = _make_clock(duration=100.0, position=50.0)
        # Three rapid seeks; only the newest should be in _latest_seek.
        clock.seek_to(10.0)
        clock.seek_to(20.0)
        clock.seek_to(30.0)
        with clock._lock:
            assert clock._latest_seek is not None
            target, generation = clock._latest_seek
            assert target == pytest.approx(30.0, abs=0.01)
            assert generation == 3

    def test_seek_generation_increments(self) -> None:
        clock = _make_clock(duration=100.0, position=50.0)
        with clock._lock:
            gen0 = clock._seek_generation
        clock.seek_to(10.0)
        clock.seek_to(20.0)
        with clock._lock:
            assert clock._seek_generation == gen0 + 2


# ----------------------------------------------------------------------
# Fake mpv IPC server: reproduces the stale time-pos bug end-to-end
# ----------------------------------------------------------------------


_FAKE_MPV_SCRIPT = '''\
import json, os, socket, sys, threading, time

socket_path = None
for arg in sys.argv[1:]:
    if arg.startswith("--input-ipc-server="):
        socket_path = arg.split("=", 1)[1]
if socket_path is None:
    sys.exit(1)

# Behavior control via environment.
# FAKE_MPV_STALE_SECONDS: after a seek, keep reporting the pre-seek
# position for this many seconds before switching to the target.
stale_seconds = float(os.environ.get("FAKE_MPV_STALE_SECONDS", "0"))

position = float(os.environ.get("FAKE_MPV_START", "0"))
paused = False
seek_target = None
seek_time = 0.0
pre_seek_position = 0.0
lock = threading.Lock()
stop = threading.Event()

def ticker():
    global position
    while not stop.is_set():
        time.sleep(0.05)
        with lock:
            if not paused and seek_target is None:
                position += 0.05

threading.Thread(target=ticker, daemon=True).start()

try:
    os.unlink(socket_path)
except OSError:
    pass
server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(socket_path)
server.listen(1)
server.settimeout(0.5)

def handle(conn):
    global position, paused, seek_target, seek_time, pre_seek_position
    stream = conn.makefile("rwb")
    while not stop.is_set():
        line = stream.readline()
        if not line:
            break
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        cmd = req.get("command", [])
        rid = req.get("request_id")
        with lock:
            if cmd[0] == "get_property" and cmd[1] == "time-pos":
                if seek_target is not None:
                    if time.monotonic() - seek_time < stale_seconds:
                        # Bug: report the pre-seek position.
                        report = pre_seek_position
                    else:
                        report = seek_target
                        position = seek_target
                        seek_target = None
                else:
                    report = position
                resp = {"error": "success", "data": report, "request_id": rid}
            elif cmd[0] == "seek":
                pre_seek_position = position
                seek_target = float(cmd[1])
                seek_time = time.monotonic()
                if stale_seconds <= 0:
                    position = seek_target
                    seek_target = None
                resp = {"error": "success", "request_id": rid}
            elif cmd[0] == "set_property" and cmd[1] == "pause":
                paused = bool(cmd[2])
                resp = {"error": "success", "request_id": rid}
            elif cmd[0] == "quit":
                resp = {"error": "success", "request_id": rid}
                stream.write(json.dumps(resp).encode() + b"\\n")
                stream.flush()
                stop.set()
                break
            else:
                resp = {"error": "success", "request_id": rid}
        stream.write(json.dumps(resp).encode() + b"\\n")
        stream.flush()
    conn.close()

while not stop.is_set():
    try:
        conn, _ = server.accept()
    except socket.timeout:
        continue
    except OSError:
        break
    threading.Thread(target=handle, args=(conn,), daemon=True).start()

server.close()
try:
    os.unlink(socket_path)
except OSError:
    pass
'''


@pytest.fixture
def fake_mpv(tmp_path: Path) -> Path:
    """Write the fake mpv script and return its path."""
    script = tmp_path / "fake_mpv.py"
    script.write_text(_FAKE_MPV_SCRIPT)
    return script


def _start_clock_with_fake_mpv(
    fake_mpv: Path,
    tmp_path: Path,
    monkeypatch,
    *,
    duration: float = 100.0,
    stale_seconds: float = 0.0,
    start_position: float = 0.0,
) -> AudioClock:
    """Start an AudioClock whose 'mpv' is the fake IPC server script."""
    monkeypatch.setenv("FAKE_MPV_STALE_SECONDS", str(stale_seconds))
    monkeypatch.setenv("FAKE_MPV_START", str(start_position))

    original_spawn = __import__("m_tui.inline_video", fromlist=["spawn_child"]).spawn_child

    def fake_spawn(args, **kwargs):
        # Replace the mpv invocation with our Python fake.
        return original_spawn(
            [sys.executable, str(fake_mpv), *args[1:]],
            **kwargs,
        )

    monkeypatch.setattr("m_tui.inline_video.spawn_child", fake_spawn)

    clock = AudioClock(
        Path("/tmp/fake-audio.opus"),
        duration=duration,
        start_position=start_position,
        parent_death_signal=False,
    )
    clock.start()
    return clock


async def _wait_for(predicate, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.02)


class TestFakeMpvIpcServer:
    """End-to-end: AudioClock talking to a fake mpv over a real socket."""

    @pytest.mark.asyncio
    async def test_clock_advances_with_fake_mpv(
        self, fake_mpv: Path, tmp_path: Path, monkeypatch
    ) -> None:
        clock = _start_clock_with_fake_mpv(fake_mpv, tmp_path, monkeypatch)
        try:
            await _wait_for(lambda: clock.ready, timeout=5.0)
            p1 = clock.position()
            await asyncio.sleep(0.3)
            p2 = clock.position()
            assert p2 > p1, f"clock did not advance: {p1} -> {p2}"
        finally:
            clock.stop()

    @pytest.mark.asyncio
    async def test_backwards_seek_with_stale_reports(
        self, fake_mpv: Path, tmp_path: Path, monkeypatch
    ) -> None:
        """The fake mpv reports the pre-seek position for 1.5s after a seek.

        Without the fix, the clock would stay pinned at the old high
        position.  With the fix, it holds the seek target until mpv
        confirms, then resyncs downward.
        """
        clock = _start_clock_with_fake_mpv(
            fake_mpv, tmp_path, monkeypatch, stale_seconds=1.5
        )
        try:
            await _wait_for(lambda: clock.ready, timeout=5.0)
            # Let it play up to ~5 seconds.
            await _wait_for(lambda: clock.position() >= 5.0, timeout=10.0)
            high_position = clock.position()
            assert high_position >= 5.0

            # Seek backwards to 1 second.
            target = clock.seek_to(1.0)
            assert target == pytest.approx(1.0, abs=0.01)

            # During the stale window, the clock must NOT jump back up.
            await asyncio.sleep(0.5)
            mid = clock.position()
            assert mid < 3.0, f"clock jumped to {mid} during stale window"

            # After the stale window, mpv confirms and the clock resyncs.
            await _wait_for(
                lambda: clock.position() < 3.0 and clock._pending_seek_target is None,
                timeout=5.0,
            )
            final = clock.position()
            assert final < 3.0, f"clock stuck at {final} after seek confirmation"

            # And it keeps playing forward from the new position.
            await asyncio.sleep(0.3)
            assert clock.position() > final
        finally:
            clock.stop()

    @pytest.mark.asyncio
    async def test_seek_while_paused_with_fake_mpv(
        self, fake_mpv: Path, tmp_path: Path, monkeypatch
    ) -> None:
        clock = _start_clock_with_fake_mpv(fake_mpv, tmp_path, monkeypatch)
        try:
            await _wait_for(lambda: clock.ready, timeout=5.0)
            await _wait_for(lambda: clock.position() >= 2.0, timeout=10.0)
            clock.set_paused(True)
            await asyncio.sleep(0.1)
            paused_pos = clock.position()

            clock.seek_to(8.0)
            await asyncio.sleep(0.2)
            # Still paused, position near the target.
            with clock._lock:
                assert clock._paused
            assert abs(clock.position() - 8.0) < 1.0
        finally:
            clock.stop()


# ----------------------------------------------------------------------
# Real-media seeking tests (ffmpeg-generated files)
# ----------------------------------------------------------------------


@pytest.fixture(scope="module")
def seek_media(tmp_path_factory) -> dict[str, Path]:
    """Create test media: a color-changing video and a long audio file."""
    root = tmp_path_factory.mktemp("seek-media")

    # Color-changing video: each second a different solid color.
    color_video = root / "colors.mp4"
    # Build 10 one-second color clips, then concat them.
    colors = [
        ("red", "red"), ("green", "green"), ("blue", "blue"),
        ("yellow", "yellow"), ("cyan", "cyan"), ("magenta", "magenta"),
        ("white", "white"), ("black", "black"), ("orange", "orange"),
        ("purple", "purple"),
    ]
    clips = []
    for i, (name, color) in enumerate(colors):
        clip = root / f"clip_{i}_{name}.mp4"
        _run_media([
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color={color}:duration=1:size=64x48:rate=5",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            str(clip),
        ])
        clips.append(clip)
    # Concat demuxer.
    concat_list = root / "concat.txt"
    concat_list.write_text(
        "".join(f"file '{c}'\n" for c in clips)
    )
    _run_media([
        "ffmpeg", "-y", "-v", "error",
        "-f", "concat", "-safe", "0",
        "-i", str(concat_list),
        "-c", "copy", str(color_video),
    ])

    # Video with audio for A/V sync seeking.
    av_video = root / "av.mp4"
    _run_media([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=duration=12:size=320x240:rate=15",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", str(av_video),
    ])

    # Long audio file.
    long_audio = root / "long.opus"
    _run_media([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=30",
        "-c:a", "libopus", str(long_audio),
    ])

    return {"colors": color_video, "av": av_video, "audio": long_audio}


def _dominant_color(rgb: bytes) -> tuple[int, int, int]:
    """Return the average RGB of a raw frame."""
    n = len(rgb) // 3
    if n == 0:
        return (0, 0, 0)
    r = sum(rgb[0::3]) // n
    g = sum(rgb[1::3]) // n
    b = sum(rgb[2::3]) // n
    return (r, g, b)


def _color_name(rgb: tuple[int, int, int]) -> str:
    r, g, b = rgb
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
    return f"unknown{rgb}"


class TestAudioPlayerSeekTo:
    """AudioPlayer.seek_to with real mpv and real audio (null output)."""

    @pytest.mark.skipif(shutil.which("mpv") is None, reason="mpv not installed")
    def test_seek_to_forward_and_backward(self, seek_media: dict[str, Path]) -> None:
        path = seek_media["audio"]
        player = AudioPlayer(
            thread_id="t1",
            message_id="m1",
            cache_key="k1",
            widget_key=("t1", "m1", 0),
            path=path,
            duration=30.0,
            label="test",
            audio_output="null",
            parent_death_signal=False,
        )
        player.start()
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and player.position() < 1.0:
                time.sleep(0.05)
            assert player.position() >= 1.0

            # Forward seek.
            target = player.seek_to(20.0)
            assert target == pytest.approx(20.0, abs=0.01)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and player.position() < 19.0:
                time.sleep(0.05)
            assert player.position() >= 19.0

            # Backward seek — the stale time-pos bug would pin the clock
            # at the old high position forever.
            target = player.seek_to(5.0)
            assert target == pytest.approx(5.0, abs=0.01)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and player.position() > 8.0:
                time.sleep(0.05)
            assert player.position() < 8.0, (
                f"clock stuck at {player.position()} after backwards seek"
            )
        finally:
            player.stop()

    @pytest.mark.skipif(shutil.which("mpv") is None, reason="mpv not installed")
    def test_seek_while_paused(self, seek_media: dict[str, Path]) -> None:
        path = seek_media["audio"]
        player = AudioPlayer(
            thread_id="t1",
            message_id="m1",
            cache_key="k1",
            widget_key=("t1", "m1", 0),
            path=path,
            duration=30.0,
            label="test",
            audio_output="null",
            parent_death_signal=False,
        )
        player.start()
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and player.position() < 1.0:
                time.sleep(0.05)
            player.toggle_pause()
            assert player.paused
            paused_pos = player.position()
            time.sleep(0.2)
            assert abs(player.position() - paused_pos) < 0.1

            player.seek_to(15.0)
            time.sleep(0.3)
            assert player.paused
            assert abs(player.position() - 15.0) < 1.0
        finally:
            player.stop()


# ----------------------------------------------------------------------
# InlineVideoController.seek_to — these need a running Textual app,
# so they live in test_inline_video.py.  Here we test the pure logic.
# ----------------------------------------------------------------------


class TestControllerSeekableProperty:
    def test_gif_not_seekable(self) -> None:
        # loop=True means GIF
        from textual.geometry import Size
        from unittest.mock import MagicMock

        app = MagicMock()
        msg_widget = MagicMock()
        metadata = VideoMetadata(duration=1.0, width=64, height=48, has_audio=False)
        controller = InlineVideoController(
            app,
            msg_widget,
            thread_id="t1",
            message_id="m1",
            cache_key="k1",
            path=Path("/tmp/fake.gif"),
            metadata=metadata,
            loop=True,
            poster_hint="",
            cell_size=Size(10, 5),
            pixel_size=(100, 50),
            kitty=False,
        )
        assert not controller.seekable
        # seek_to is a no-op for GIFs: position is unchanged.
        before = controller.position()
        result = controller.seek_to(0.5)
        after = controller.position()
        assert abs(result - before) < 0.1
        assert abs(after - before) < 0.1

    def test_video_seekable(self) -> None:
        from textual.geometry import Size
        from unittest.mock import MagicMock

        app = MagicMock()
        msg_widget = MagicMock()
        metadata = VideoMetadata(duration=10.0, width=64, height=48, has_audio=False)
        controller = InlineVideoController(
            app,
            msg_widget,
            thread_id="t1",
            message_id="m1",
            cache_key="k1",
            path=Path("/tmp/fake.mp4"),
            metadata=metadata,
            loop=False,
            poster_hint="",
            cell_size=Size(10, 5),
            pixel_size=(100, 50),
            kitty=False,
        )
        assert controller.seekable


# ----------------------------------------------------------------------
# Presentation-clock regressions (review round 2): a seek made while
# paused must survive resume(); a start-paused viewer player must advance
# after resume(); and a dead audio clock must not make the position jump.
# Pure clock logic — no processes, no Textual app, no real media.
# ----------------------------------------------------------------------


def _make_clock_controller(duration: float = 60.0) -> InlineVideoController:
    from textual.geometry import Size
    from unittest.mock import MagicMock

    metadata = VideoMetadata(duration=duration, width=64, height=48, has_audio=False)
    return InlineVideoController(
        MagicMock(),
        MagicMock(),
        thread_id="t1",
        message_id="m1",
        cache_key="k1",
        path=Path("/tmp/fake.mp4"),
        metadata=metadata,
        loop=False,
        poster_hint="",
        cell_size=Size(10, 5),
        pixel_size=(100, 50),
        kitty=False,
    )


def _make_clock_viewer_player(duration: float = 60.0, **kwargs):
    from unittest.mock import MagicMock

    from m_tui.media_viewer import _ViewerPlayer

    metadata = VideoMetadata(duration=duration, width=64, height=48, has_audio=False)
    kwargs.setdefault("audio_available", False)
    return _ViewerPlayer(
        MagicMock(),
        MagicMock(),
        path=Path("/tmp/fake.mp4"),
        metadata=metadata,
        loop=False,
        **kwargs,
    )


def _fake_dead_audio(position: float):
    """An AudioClock stand-in whose IPC thread died at ``position``."""
    from unittest.mock import MagicMock

    audio = MagicMock()
    audio.error = "ipc died"
    audio.ready = True
    audio.position.return_value = position
    return audio


class TestPausedSeekResumeClock:
    """Pause at ~5 s, seek to 40 s, resume: playback must continue from
    ~40 s.  Previously resume() only grew _paused_total and ignored
    _pause_position, so the clock fell back to the pre-pause position."""

    def test_controller_paused_seek_then_resume_keeps_target(self) -> None:
        c = _make_clock_controller()
        c.start_position = 5.0
        c._clock_started = time.monotonic()
        c.pause()
        assert abs(c.position() - 5.0) < 0.5
        c.seek_to(40.0)
        assert abs(c.position() - 40.0) < 0.5  # paused position follows the seek
        c.resume()
        time.sleep(0.15)
        assert abs(c.position() - 40.15) < 0.75

    def test_viewer_paused_seek_then_resume_keeps_target(self) -> None:
        p = _make_clock_viewer_player()
        p.start_position = 5.0
        p._clock_started = time.monotonic()
        p.pause()
        assert abs(p.position() - 5.0) < 0.5
        p.seek_to(40.0)
        assert abs(p.position() - 40.0) < 0.5
        p.resume()
        time.sleep(0.15)
        assert abs(p.position() - 40.15) < 0.75

    def test_controller_plain_pause_resume_continues(self) -> None:
        """Guard: the resume rebase must not break an ordinary pause/resume."""
        c = _make_clock_controller()
        c.start_position = 3.0
        c._clock_started = time.monotonic() - 2.0  # ~5 s in
        c.pause()
        paused_at = c.position()
        assert abs(paused_at - 5.0) < 0.5
        time.sleep(0.1)
        assert abs(c.position() - paused_at) < 0.01  # frozen while paused
        c.resume()
        time.sleep(0.1)
        assert abs(c.position() - (paused_at + 0.1)) < 0.5

    def test_viewer_plain_pause_resume_continues(self) -> None:
        p = _make_clock_viewer_player()
        p.start_position = 3.0
        p._clock_started = time.monotonic() - 2.0
        p.pause()
        paused_at = p.position()
        time.sleep(0.1)
        assert abs(p.position() - paused_at) < 0.01
        p.resume()
        time.sleep(0.1)
        assert abs(p.position() - (paused_at + 0.1)) < 0.5


class TestStartPausedResumeClock:
    """_ViewerPlayer(start_paused=True) never set _pause_started, so the
    old resume() added the whole monotonic uptime to _paused_total and
    the clock stayed frozen at start_position (video frozen after a
    resize while paused)."""

    def test_viewer_start_paused_resume_advances(self) -> None:
        p = _make_clock_viewer_player(start_position=20.0, start_paused=True)
        time.sleep(0.2)
        assert abs(p.position() - 20.0) < 0.01  # frozen while paused
        p.resume()
        time.sleep(0.2)
        assert 20.1 <= p.position() < 21.0

    def test_viewer_start_paused_seek_then_resume(self) -> None:
        """Resize while paused after a seek: the new player starts paused
        at the seek target and must run from there after resume."""
        p = _make_clock_viewer_player(start_position=33.0, start_paused=True)
        p.seek_to(41.0)
        assert abs(p.position() - 41.0) < 0.01
        p.resume()
        time.sleep(0.2)
        assert 41.1 <= p.position() < 42.0


class TestAudioErrorFallbackClock:
    """When the audio clock dies mid-playback, the monotonic fallback must
    continue from about the last audio position — not jump to a stale
    value left over from an earlier pause/seek."""

    def test_controller_audio_error_rebases_fallback(self) -> None:
        c = _make_clock_controller()
        # Monotonic clock stale at ~5 s (as left by an earlier pause/seek).
        c.start_position = 5.0
        c._clock_started = time.monotonic() - 0.2
        c.audio = _fake_dead_audio(12.0)
        assert abs(c.absolute_position() - 12.0) < 0.5
        time.sleep(0.1)
        pos = c.absolute_position()
        assert 12.0 <= pos < 13.0

    def test_viewer_audio_error_rebases_fallback(self) -> None:
        p = _make_clock_viewer_player()
        p.start_position = 5.0
        p._clock_started = time.monotonic() - 0.2
        p.audio = _fake_dead_audio(12.0)
        assert abs(p.absolute_position() - 12.0) < 0.5
        time.sleep(0.1)
        pos = p.absolute_position()
        assert 12.0 <= pos < 13.0

    def test_viewer_audio_error_rebase_is_one_time(self) -> None:
        """The rebase happens once; later calls keep advancing the clock
        instead of re-anchoring onto a moving target."""
        p = _make_clock_viewer_player()
        p.start_position = 5.0
        p._clock_started = time.monotonic() - 0.2
        p.audio = _fake_dead_audio(12.0)
        first = p.absolute_position()
        assert abs(first - 12.0) < 0.5
        time.sleep(0.1)
        assert p.absolute_position() > first

    def test_controller_audio_error_while_paused_updates_pause_position(self) -> None:
        c = _make_clock_controller()
        c.start_position = 5.0
        c._clock_started = time.monotonic()
        c.pause()
        c.audio = _fake_dead_audio(12.0)
        assert abs(c.position() - 12.0) < 0.5
