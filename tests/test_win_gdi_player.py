"""Tests for the lightweight Win32 GDI video/GIF player."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from m_tui.media import VideoMetadata, probe_video_metadata
from m_tui.win_gdi_player import (
    WinGDIPlayer,
    build_gdi_ffmpeg_args,
    compute_gdi_dimensions,
)


def test_build_gdi_ffmpeg_args_alignment_and_safety():
    args = build_gdi_ffmpeg_args(
        Path("C:/tmp/test.mp4"), 641, 361, fps=30, loop=True, start_position=2.5
    )
    assert args[0] == "ffmpeg"
    assert "-threads" in args and "2" in args
    assert "-stream_loop" in args and "-1" in args
    assert "-ss" in args and "2.500" in args
    assert "-pix_fmt" in args and "bgr24" in args
    vf_idx = args.index("-vf") + 1
    assert "scale=644:360:" in args[vf_idx]


def test_compute_gdi_dimensions_respects_rotation_and_alignment():
    portrait = VideoMetadata(duration=5.0, width=1920, height=1080, rotation=90, has_audio=False)
    w, h = compute_gdi_dimensions(portrait, 1920, 1080)
    assert w % 4 == 0
    assert h % 2 == 0
    assert h > w
    assert h <= 720


@pytest.mark.skipif(
    os.name != "nt" or shutil.which("ffmpeg") is None,
    reason="Windows + ffmpeg required",
)
def test_win_gdi_player_plays_pauses_seeks_and_stops(tmp_path: Path):
    mp4 = tmp_path / "sample.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=teal:s=320x180:d=3",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(mp4),
        ],
        check=True,
    )
    meta = probe_video_metadata(mp4)
    closed: list[bool] = []
    player = WinGDIPlayer(
        mp4,
        meta,
        loop=False,
        audio_output="null",
        on_close=lambda: closed.append(True),
    )
    player.start()
    try:
        deadline = time.monotonic() + 3.0
        while player._current_frame is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert player.is_running
        assert player._current_frame is not None
        player._toggle_pause()
        assert player._paused is True
        player._seek_to(1.2)
        time.sleep(0.15)
        player._toggle_pause()
        assert player._paused is False
    finally:
        player.stop()
    assert not player.is_running
    assert closed == [True]


def test_win_gdi_player_volume_layout_and_controls():
    from m_tui.inline_video import build_audio_mpv_args

    args = build_audio_mpv_args(
        Path("C:/tmp/test.mp4"), Path("C:/tmp/mpv.sock"), volume=45
    )
    assert "--volume=45" in args

    meta = VideoMetadata(duration=10.0, width=640, height=360, rotation=0, has_audio=True)
    player = WinGDIPlayer(Path("C:/tmp/test.mp4"), meta, loop=False, audio_output="null")
    player.audio_available = True

    rects = player._layout(640, 460)
    assert "mute" in rects and "volume" in rects and "vol_pct" in rects
    assert rects["mute"][2] < rects["volume"][0]
    assert rects["volume"][2] < rects["vol_pct"][0]

    # Set volume clamps 0..100 and auto-mutes at 0, unmutes when raised > 0
    player._set_volume(65)
    assert player._volume == 65 and not player._muted
    player._set_volume(0)
    assert player._volume == 0 and player._muted
    player._toggle_mute()
    assert not player._muted and player._volume == 65
    player._toggle_mute()
    assert player._muted and player._volume == 65
    player._set_volume(30)
    assert not player._muted and player._volume == 30
    player._set_volume(150)
    assert player._volume == 100
    player._set_volume(-20)
    assert player._volume == 0 and player._muted

    # Slider x mapping hits 0% on left edge and 100% on right edge
    vr = rects["volume"]
    assert player._volume_at_x(640, 460, vr[0]) == 0
    assert player._volume_at_x(640, 460, vr[2]) == 100
    mid = (vr[0] + vr[2]) // 2
    assert 45 <= player._volume_at_x(640, 460, mid) <= 55
