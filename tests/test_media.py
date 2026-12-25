"""Unit tests for the media cache, safe image loading, and type detection."""

from __future__ import annotations

import io
import os
from private_storage import assert_private
from pathlib import Path

import pytest
from PIL import Image as PILImage
from PIL import ImageStat

from m_tui.media import (
    MAX_IMAGE_PIXELS,
    MediaError,
    build_mpv_args,
    delete_cached_media,
    detect_media_kind,
    extract_poster_frame,
    format_duration,
    load_image_safely,
    media_cache_dir,
    media_cache_key,
    media_cache_path,
    poster_cache_path,
    store_in_cache,
)


def _make_png(width: int = 10, height: int = 10, color: tuple[int, int, int] = (255, 0, 0)) -> bytes:
    img = PILImage.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_jpeg(width: int = 10, height: int = 10) -> bytes:
    img = PILImage.new("RGB", (width, height), (0, 255, 0))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def _brightness(path: Path) -> float:
    with PILImage.open(path) as image:
        return ImageStat.Stat(image.convert("L")).mean[0]


# -- cache directory and key ------------------------------------------------


def test_media_cache_dir_uses_xdg_and_sets_0700(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    path = media_cache_dir()
    assert path == tmp_path / "m-tui" / "media"
    assert_private(path, 0o700)


def test_media_cache_dir_defaults_to_home_cache(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    path = media_cache_dir()
    assert path == tmp_path / ".cache" / "m-tui" / "media"


def test_media_cache_key_is_sha256_not_raw_ids():
    key = media_cache_key("thread-123", "att-456")
    assert len(key) == 64  # sha256 hex
    assert "thread-123" not in key
    assert "att-456" not in key
    # Deterministic.
    assert key == media_cache_key("thread-123", "att-456")
    # Different inputs produce different keys.
    assert key != media_cache_key("thread-123", "att-789")


def test_store_in_cache_atomic_and_0600(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    data = _make_png()
    path = store_in_cache("t1", "a1", data)
    assert path.exists()
    assert path.read_bytes() == data
    assert_private(path, 0o600)
    # No leftover temp files.
    assert len(list(path.parent.iterdir())) == 1


def test_delete_cached_media_removes_file_and_poster(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    data = _make_png()
    path = store_in_cache("t1", "a1", data)
    poster = poster_cache_path("t1", "a1")
    old_poster = poster.parent / (media_cache_key("t1", "a1") + ".poster.jpg")
    poster.write_bytes(b"poster2")
    old_poster.write_bytes(b"poster")
    assert poster.name.endswith(".poster2.jpg")
    assert path.exists() and poster.exists() and old_poster.exists()
    delete_cached_media("t1", "a1")
    assert not path.exists()
    assert not poster.exists()
    assert not old_poster.exists()


def test_cache_cap_removes_oldest_first(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    cache = media_cache_dir()
    # Fill the cache beyond a small cap.
    import m_tui.media as media_mod

    original_cap = media_mod.MEDIA_CACHE_CAP_BYTES
    try:
        media_mod.MEDIA_CACHE_CAP_BYTES = 100
        for i in range(10):
            store_in_cache("t", f"a{i}", b"x" * 50)
        # After cap enforcement, total should be <= 100 bytes.
        total = sum(f.stat().st_size for f in cache.iterdir() if f.is_file())
        assert total <= 100
    finally:
        media_mod.MEDIA_CACHE_CAP_BYTES = original_cap


# -- content-based type detection -------------------------------------------


def test_detect_media_kind_from_content():
    assert detect_media_kind(_make_png()) == "image"
    assert detect_media_kind(_make_jpeg()) == "image"
    assert detect_media_kind(b"GIF89a...") == "gif"
    assert detect_media_kind(b"\x00\x00\x00\x18ftypmp42...") == "video"
    assert detect_media_kind(b"\x1a\x45\xdf\xa3...") == "video"
    assert detect_media_kind(b"hello world") == "file"
    assert detect_media_kind(b"") == "file"


def test_detect_ignores_filename():
    # A PNG named ".mp4" is still detected as image from content.
    png_data = _make_png()
    assert detect_media_kind(png_data) == "image"


# -- safe image loading ------------------------------------------------------


def test_load_image_safely_basic(tmp_path):
    path = tmp_path / "test.png"
    path.write_bytes(_make_png(20, 15))
    img = load_image_safely(path)
    assert img.size == (20, 15)


def test_load_image_safely_corrupt_fails(tmp_path):
    path = tmp_path / "corrupt.png"
    path.write_bytes(b"this is not a real image")
    with pytest.raises(MediaError):
        load_image_safely(path)


def test_load_image_safely_truncated_fails(tmp_path):
    path = tmp_path / "truncated.png"
    data = _make_png(50, 50)
    path.write_bytes(data[: len(data) // 2])
    with pytest.raises(MediaError):
        load_image_safely(path)


def test_load_image_safely_huge_pixels_fails(tmp_path):
    # Create an image that exceeds the pixel cap.
    path = tmp_path / "huge.png"
    # 7000x7000 = 49MP > 40MP cap
    img = PILImage.new("RGB", (7000, 7000))
    img.save(path, format="PNG")
    with pytest.raises(MediaError, match="too large"):
        load_image_safely(path)


def test_load_image_safely_exif_orientation(tmp_path):
    """EXIF rotation is applied correctly."""
    # Create a 20x10 image with EXIF orientation 6 (rotate 90 CW).
    img = PILImage.new("RGB", (20, 10), (255, 0, 0))
    exif = img.getexif()
    exif[0x0112] = 6  # Rotate 90 CW
    path = tmp_path / "rotated.jpg"
    img.save(path, format="JPEG", exif=exif)
    result = load_image_safely(path)
    # After rotation, dimensions should be swapped.
    assert result.size == (10, 20)


# -- mpv argument building ---------------------------------------------------


def test_build_mpv_args_kitty():
    args = build_mpv_args(Path("/tmp/video.mp4"), loop=False, kitty_graphics=True)
    assert args[0] == "mpv"
    assert "--no-config" in args
    assert "--ytdl=no" in args
    assert "--vo=kitty" in args
    assert "--loop-file=inf" not in args
    assert args[-1] == str(Path("/tmp/video.mp4"))
    # All args are strings, no shell.
    assert all(isinstance(a, str) for a in args)


def test_build_mpv_args_tct_fallback():
    args = build_mpv_args(Path("/tmp/video.mp4"), loop=False, kitty_graphics=False)
    assert "--vo=tct" in args


def test_build_mpv_args_loop_for_gif():
    args = build_mpv_args(Path("/tmp/anim.gif"), loop=True, kitty_graphics=True)
    assert "--loop-file=inf" in args


def test_build_mpv_args_absolute_path_only():
    args = build_mpv_args(Path("/abs/path/video.mp4").absolute(), loop=False, kitty_graphics=False)
    assert args[-1] == str(Path("/abs/path/video.mp4").absolute())
    assert os.path.isabs(args[-1])


def test_build_mpv_args_native_window():
    video_args = build_mpv_args(
        Path("/tmp/video.mp4"), loop=False, kitty_graphics=False, native_window=True
    )
    assert "--vo=tct" not in video_args
    assert "--vo=kitty" not in video_args
    assert "--force-window=yes" in video_args
    assert "--ontop" in video_args
    assert "--keep-open=yes" in video_args
    assert "--loop-file=inf" not in video_args

    gif_args = build_mpv_args(
        Path("/tmp/anim.gif"), loop=True, kitty_graphics=False, native_window=True
    )
    assert "--vo=tct" not in gif_args
    assert "--loop-file=inf" in gif_args
    assert "--keep-open=yes" not in gif_args


# -- duration formatting -----------------------------------------------------


def test_format_duration():
    assert format_duration(0) == "0:00"
    assert format_duration(5) == "0:05"
    assert format_duration(65) == "1:05"
    assert format_duration(125) == "2:05"
    assert format_duration(3600) == "60:00"


# -- ffmpeg availability -----------------------------------------------------


def test_ffmpeg_tools_available():
    import shutil

    # These are installed on the test machine; if not, skip.
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not installed")


def test_extract_poster_frame(tmp_path):
    import shutil

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not installed")
    # Create a tiny video with ffmpeg testsrc.
    video = tmp_path / "test.mp4"
    import subprocess

    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc=duration=2:size=64x48:rate=10",
            "-pix_fmt", "yuv420p", str(video),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    poster = tmp_path / "poster.jpg"
    result = extract_poster_frame(video, poster)
    assert result.exists()
    assert result.stat().st_size > 0
    # Poster is a valid JPEG.
    assert result.read_bytes().startswith(b"\xFF\xD8\xFF")


def test_extract_poster_frame_skips_black_opening_in_short_clip(tmp_path):
    import shutil
    import subprocess

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not installed")
    video = tmp_path / "black-start.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "color=black:duration=1:size=64x48:rate=10",
            "-f", "lavfi", "-i", "testsrc2=duration=1:size=64x48:rate=10",
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
            "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            str(video),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    first_frame = tmp_path / "first.jpg"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-i", str(video),
            "-frames:v", "1", str(first_frame),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    assert _brightness(first_frame) < 1

    poster = extract_poster_frame(video, tmp_path / "poster2.jpg")
    assert _brightness(poster) > 10


def test_extract_poster_frame_one_frame_gif(tmp_path):
    import shutil
    import subprocess

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not installed")
    gif = tmp_path / "one-frame.gif"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=duration=0.1:size=64x48:rate=10",
            "-frames:v", "1", str(gif),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    poster = extract_poster_frame(gif, tmp_path / "gif-poster.jpg")
    assert poster.read_bytes().startswith(b"\xFF\xD8\xFF")
    assert poster.stat().st_size > 0
