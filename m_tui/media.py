"""Media cache, safe image loading, and poster extraction for m-tui.

All media is treated as untrusted: types are detected from content (magic
bytes), Pillow pixel counts are capped, DecompressionBomb warnings are
errors, and ffmpeg/ffprobe run with a timeout, ``-nostdin`` and a strict
protocol whitelist.  Everything here runs off the UI thread.
"""

from __future__ import annotations

import asyncio
import ctypes
from functools import lru_cache
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import warnings
from dataclasses import dataclass
from pathlib import Path

from PIL import Image as PILImage

MEDIA_DIR_NAME = "m-tui/media"
MEDIA_CACHE_CAP_BYTES = 200 * 1024 * 1024  # 200 MiB
MAX_IMAGE_PIXELS = 40_000_000  # 40 MP decode cap
MAX_AUTO_DOWNLOAD_BYTES = 16 * 1024 * 1024  # 16 MiB
FFMPEG_TIMEOUT_SECONDS = 30.0

_JPEG_MAGIC = b"\xFF\xD8\xFF"
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_GIF_MAGIC = b"GIF8"
_WEBP_MAGIC = b"RIFF"
_MP4_MAGIC = b"\x00\x00\x00"


class MediaError(Exception):
    """A media operation failed with a message safe to show the user."""


@dataclass(frozen=True, slots=True)
class VideoMetadata:
    """Stream properties needed to size and clock inline playback."""

    duration: float = 0.0
    width: int = 0
    height: int = 0
    rotation: int = 0
    has_audio: bool = False


def media_cache_dir(environ: dict[str, str] | None = None) -> Path:
    """Return the media cache directory, creating it with 0700 perms."""
    env = environ if environ is not None else os.environ
    xdg = env.get("XDG_CACHE_HOME", "").strip()
    base = Path(xdg) if xdg else Path.home() / ".cache"
    path = base / MEDIA_DIR_NAME
    from .privacy import private_directory

    private_directory(path)
    return path


@lru_cache(maxsize=4096)
def media_cache_key(thread_id: str, attachment_id: str) -> str:
    """SHA-256 of thread id + attachment id; never raw ids or sender names."""
    digest = hashlib.sha256()
    digest.update(thread_id.encode("utf-8"))
    digest.update(b"\x00")
    digest.update(attachment_id.encode("utf-8"))
    return digest.hexdigest()


def media_cache_path(thread_id: str, attachment_id: str, *, environ: dict[str, str] | None = None) -> Path:
    return media_cache_dir(environ) / media_cache_key(thread_id, attachment_id)


def poster_cache_path(thread_id: str, attachment_id: str, *, environ: dict[str, str] | None = None) -> Path:
    return media_cache_dir(environ) / (media_cache_key(thread_id, attachment_id) + ".poster2.jpg")


class MediaSizeCache:
    """Bounded, corruption-tolerant mapping of hashed keys to upright pixels.

    Reads and writes are synchronous so callers can run them with
    ``run_off_ui``. The app debounces ``flush``; this class only owns the
    atomic file format and its memory bound.
    """

    FILE_NAME = "sizes.json"
    MAX_ENTRIES = 1024

    def __init__(self, cache_dir: Path, *, max_entries: int = MAX_ENTRIES) -> None:
        self.path = cache_dir / self.FILE_NAME
        self.max_entries = max(1, int(max_entries))
        self._sizes: dict[str, tuple[int, int]] = {}
        self._dirty = False
        self._generation = 0
        self._lock = threading.Lock()

    @staticmethod
    def _valid_entry(key: object, value: object) -> bool:
        if not isinstance(key, str) or len(key) != 64:
            return False
        try:
            int(key, 16)
        except ValueError:
            return False
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            return False
        return all(
            isinstance(dimension, int)
            and not isinstance(dimension, bool)
            and 0 < dimension <= 100_000_000
            for dimension in value
        )

    def load(self) -> dict[str, tuple[int, int]]:
        """Load valid entries, treating missing or corrupt data as empty."""
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        loaded = {
            key: (int(value[0]), int(value[1]))
            for key, value in payload.items()
            if self._valid_entry(key, value)
        }
        with self._lock:
            self._sizes = dict(list(loaded.items())[-self.max_entries:])
            self._dirty = False
            self._generation = 0
            return dict(self._sizes)

    def get(self, key: str) -> tuple[int, int] | None:
        with self._lock:
            return self._sizes.get(key)

    def put(self, key: str, width: int, height: int) -> bool:
        """Remember one upright size and report whether it changed."""
        if not self._valid_entry(key, [width, height]):
            return False
        value = (int(width), int(height))
        with self._lock:
            if self._sizes.get(key) == value:
                return False
            self._sizes.pop(key, None)
            self._sizes[key] = value
            while len(self._sizes) > self.max_entries:
                self._sizes.pop(next(iter(self._sizes)))
            self._dirty = True
            self._generation += 1
            return True

    def discard(self, key: str) -> None:
        with self._lock:
            if self._sizes.pop(key, None) is not None:
                self._dirty = True
                self._generation += 1

    def flush(self) -> None:
        """Atomically write the bounded mapping with 0600 permissions."""
        with self._lock:
            if not self._dirty:
                return
            payload = {key: list(value) for key, value in self._sizes.items()}
            generation = self._generation
        temporary = ""
        try:
            fd, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=".sizes-")
            if os.name != "nt":
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, separators=(",", ":"), sort_keys=True)
            os.replace(temporary, self.path)
            os.chmod(self.path, 0o600)
            with self._lock:
                self._dirty = self._generation != generation
        except BaseException:
            with self._lock:
                self._dirty = True
            raise
        finally:
            if temporary:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass


def detect_media_kind(data: bytes) -> str:
    """Detect media kind from content magic bytes, not from the file name.

    Audio-only containers (Ogg/Opus, MP3, audio-only MP4/M4A) are reported
    as "audio" so a voice message is never mistaken for a video.
    """
    if data.startswith(_JPEG_MAGIC) or data.startswith(_PNG_MAGIC):
        return "image"
    if data.startswith(_GIF_MAGIC):
        return "gif"
    if data.startswith(_WEBP_MAGIC) and data[8:12] == b"WEBP":
        return "image"
    # Ogg container (Opus/Vorbis voice messages).
    if data.startswith(b"OggS"):
        return "audio"
    # MP3: ID3 tag or an MPEG frame sync (layer bits not reserved).
    if data.startswith(b"ID3"):
        return "audio"
    if (
        len(data) >= 2
        and data[0] == 0xFF
        and (data[1] & 0xE0) == 0xE0
        and ((data[1] >> 1) & 0x03) != 0
    ):
        return "audio"
    # MP4/MOV: bytes 4-8 are 'ftyp'.  Scan the hdlr boxes to tell an
    # audio-only file (M4A voice message) apart from a real video.
    # hdlr full box: type(4) version/flags(4) pre_defined(4) handler_type(4),
    # so the handler type sits 12 bytes after the 'hdlr' fourcc.
    if len(data) >= 12 and data[4:8] == b"ftyp":
        has_video = False
        has_audio = False
        index = 0
        while True:
            index = data.find(b"hdlr", index)
            if index < 0 or index + 16 > len(data):
                break
            handler = data[index + 12:index + 16]
            if handler == b"vide":
                has_video = True
            elif handler == b"soun":
                has_audio = True
            index += 4
        if has_audio and not has_video:
            return "audio"
        return "video"
    # WebM/MKV
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "video"
    return "file"


def _enforce_cache_cap(cache_dir: Path, cap_bytes: int | None = None) -> None:
    """Remove oldest files first until the cache is under the cap."""
    if cap_bytes is None:
        cap_bytes = MEDIA_CACHE_CAP_BYTES
    entries: list[tuple[float, Path]] = []
    total = 0
    for entry in cache_dir.iterdir():
        if not entry.is_file():
            continue
        try:
            stat = entry.stat()
        except OSError:
            continue
        entries.append((stat.st_mtime, entry))
        total += stat.st_size
    if total <= cap_bytes:
        return
    entries.sort(key=lambda item: item[0])
    for _, path in entries:
        if total <= cap_bytes:
            break
        try:
            size = path.stat().st_size
            path.unlink()
            total -= size
        except OSError:
            continue


def store_in_cache(thread_id: str, attachment_id: str, data: bytes, *, environ: dict[str, str] | None = None) -> Path:
    """Atomically write bytes into the media cache with 0600 perms."""
    cache_dir = media_cache_dir(environ)
    target = cache_dir / media_cache_key(thread_id, attachment_id)
    fd, tmp_name = tempfile.mkstemp(dir=cache_dir, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as stream:
            if os.name != "nt":
                os.fchmod(fd, 0o600)
            stream.write(data)
        os.replace(tmp_name, target)
        os.chmod(target, 0o600)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    _enforce_cache_cap(cache_dir)
    return target


def delete_cached_media(thread_id: str, attachment_id: str, *, environ: dict[str, str] | None = None) -> None:
    """Remove cached media and derived poster for an attachment."""
    cache_dir = media_cache_dir(environ)
    for path in (
        cache_dir / media_cache_key(thread_id, attachment_id),
        cache_dir / (media_cache_key(thread_id, attachment_id) + ".poster.jpg"),
        cache_dir / (media_cache_key(thread_id, attachment_id) + ".poster2.jpg"),
    ):
        try:
            path.unlink()
        except OSError:
            pass


def load_image_safely(path: Path) -> PILImage.Image:
    """Open an image with Pillow, enforcing pixel caps and EXIF orientation.

    Raises MediaError on any failure (corrupt, truncated, decompression bomb,
    unsupported format).  The returned image is fully loaded and transposed
    according to its EXIF orientation tag.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("error", PILImage.DecompressionBombWarning)
        try:
            with PILImage.open(path) as img:
                # Check dimensions BEFORE load() to reject huge images early.
                width, height = img.size
                if width * height > MAX_IMAGE_PIXELS:
                    raise MediaError(
                        f"image is too large to decode: {width}x{height} pixels "
                        f"exceeds the {MAX_IMAGE_PIXELS} pixel limit"
                    )
                img.load()
                try:
                    exif = img.getexif()
                    orientation = exif.get(0x0112, 1) if exif else 1
                except Exception:
                    orientation = 1
                result = img.copy()
        except PILImage.DecompressionBombWarning as exc:
            raise MediaError(f"image exceeds safe decode limits: {exc}") from exc
        except MediaError:
            raise
        except Exception as exc:
            raise MediaError(f"cannot decode image: {exc}") from exc
    # Apply EXIF orientation (1=normal .. 8=rotate 270 + flip)
    transpose_map = {
        2: PILImage.Transpose.FLIP_LEFT_RIGHT,
        3: PILImage.Transpose.ROTATE_180,
        4: PILImage.Transpose.FLIP_TOP_BOTTOM,
        5: PILImage.Transpose.TRANSPOSE,
        6: PILImage.Transpose.ROTATE_270,
        7: PILImage.Transpose.TRANSVERSE,
        8: PILImage.Transpose.ROTATE_90,
    }
    method = transpose_map.get(orientation)
    if method is not None:
        result = result.transpose(method)
    return result


def _run_fftool(args: list[str]) -> subprocess.CompletedProcess[bytes]:
    """Run ffmpeg/ffprobe with safety flags; never through a shell."""
    tool = args[0]
    full_args = [tool]
    # -nostdin is only valid for ffmpeg, not ffprobe.
    if tool == "ffmpeg":
        full_args.append("-nostdin")
    full_args.extend(["-protocol_whitelist", "file,pipe"])
    full_args.extend(args[1:])
    try:
        return subprocess.run(
            full_args,
            capture_output=True,
            timeout=FFMPEG_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError as exc:
        raise MediaError(f"{tool} is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise MediaError(f"{tool} timed out after {FFMPEG_TIMEOUT_SECONDS:g}s") from exc


def probe_video_duration(path: Path) -> float:
    """Return the duration of a video/GIF in seconds via ffprobe."""
    result = _run_fftool([
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        "-i", str(path),
    ])
    if result.returncode != 0:
        raise MediaError("ffprobe could not read the media file")
    try:
        return float(result.stdout.decode("utf-8", "replace").strip())
    except ValueError as exc:
        raise MediaError("ffprobe returned an unparseable duration") from exc


def probe_video_metadata(path: Path) -> VideoMetadata:
    """Probe duration, displayed dimensions, rotation, and audio presence."""
    if not path.is_absolute():
        raise MediaError("video probe requires an absolute cache path")
    result = _run_fftool([
        "ffprobe",
        "-v", "error",
        "-show_streams",
        "-show_format",
        "-of", "json",
        "-i", str(path),
    ])
    if result.returncode != 0:
        raise MediaError("ffprobe could not read the media file")
    try:
        payload = json.loads(result.stdout.decode("utf-8"))
        streams = payload.get("streams", [])
        video = next(stream for stream in streams if stream.get("codec_type") == "video")
        duration = float(payload.get("format", {}).get("duration", 0.0) or 0.0)
        if not duration:
            duration = float(video.get("duration", 0.0) or 0.0)
        width = int(video.get("width", 0) or 0)
        height = int(video.get("height", 0) or 0)
        rotation = int(video.get("tags", {}).get("rotate", 0) or 0)
        for side_data in video.get("side_data_list", []):
            if "rotation" in side_data:
                rotation = int(side_data["rotation"])
                break
        sample_aspect_ratio = str(video.get("sample_aspect_ratio", "") or "")
        try:
            sar_width, sar_height = (
                int(value) for value in sample_aspect_ratio.split(":", 1)
            )
        except (TypeError, ValueError):
            sar_width = sar_height = 0
        if (
            width > 0
            and sar_width > 0
            and sar_height > 0
            and sar_width != sar_height
        ):
            width = max(1, round(width * sar_width / sar_height))
        # ffmpeg autorotates before filtering.  Swap the probe dimensions
        # for quarter turns so the scale destination has the displayed aspect.
        if abs(rotation) % 180 == 90:
            width, height = height, width
        return VideoMetadata(
            duration=max(0.0, duration),
            width=max(0, width),
            height=max(0, height),
            rotation=rotation,
            has_audio=any(stream.get("codec_type") == "audio" for stream in streams),
        )
    except (ValueError, TypeError, StopIteration, json.JSONDecodeError) as exc:
        raise MediaError("ffprobe returned unparseable video metadata") from exc


def extract_poster_frame(source: Path, dest: Path) -> Path:
    """Extract a representative video/GIF frame as a JPEG poster via ffmpeg."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".poster-", suffix=".jpg")
    os.close(fd)
    try:
        result = _run_fftool([
            "ffmpeg",
            "-y",
            "-v", "error",
            "-i", str(source),
            "-vf", "thumbnail=90",
            "-frames:v", "1",
            "-q:v", "3",
            tmp_name,
        ])
        if result.returncode != 0 or not Path(tmp_name).exists() or Path(tmp_name).stat().st_size == 0:
            raise MediaError("ffmpeg could not extract a poster frame")
        os.replace(tmp_name, dest)
        os.chmod(dest, 0o600)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return dest


def get_display_pixel_size(
    max_cells_wide: int = 80,
    max_cells_tall: int = 16,
    *,
    floor_width: int = 1280,
    floor_height: int = 960,
) -> tuple[int, int]:
    """Derive pixel dimensions from the terminal cell size and a cell box.

    Returns (max_width_px, max_height_px) for downscaling images. The result
    is the greater of the cell-derived size and the floor, so images are
    never downscaled below a reasonable minimum resolution.
    """
    from textual_image._terminal import get_cell_size

    cell = get_cell_size()
    cell_w = max(1, cell.width)
    cell_h = max(1, cell.height)
    derived_w = max_cells_wide * cell_w
    derived_h = max_cells_tall * cell_h
    return max(derived_w, floor_width), max(derived_h, floor_height)


# Pixel limits for inline images and the photo viewer.
#
# Inline photos are decoded near the size they are really shown at: the
# 80x16 cell box times the real cell pixel size, plus headroom.  There is
# deliberately no 1280x960 floor — a floor that large made every decode
# hold megabytes the chat never displays.
INLINE_IMAGE_HEADROOM = 1.25


def inline_image_max_px() -> tuple[int, int]:
    """Largest pixel box an inline photo can occupy, with headroom.

    Derived from the terminal cell size at call time so a terminal whose
    cells grew gets larger decodes on the next load.
    """
    width, height = get_display_pixel_size(80, 16, floor_width=1, floor_height=1)
    return (
        max(1, round(width * INLINE_IMAGE_HEADROOM)),
        max(1, round(height * INLINE_IMAGE_HEADROOM)),
    )


INLINE_IMAGE_MAX_PX = inline_image_max_px()
VIEWER_IMAGE_MAX_PX = get_display_pixel_size(200, 50, floor_width=2560, floor_height=1600)

# Shared byte budget for decoded inline photos and video posters. Wanted
# images are never evicted, so this can be exceeded by the visible work set.
MAX_DECODED_IMAGE_BYTES = 96 * 1024 * 1024

# At most two image decodes run at once, in any thread. More concurrent
# decodes only thrash the CPU and hold full-size pixel buffers while the
# visible photos wait their turn.
MAX_CONCURRENT_DECODES = 2
_DECODE_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_DECODES)

# EXIF orientation tag -> transpose, shared by the safe loaders below.
_TRANSPOSE_MAP = {
    2: PILImage.Transpose.FLIP_LEFT_RIGHT,
    3: PILImage.Transpose.ROTATE_180,
    4: PILImage.Transpose.FLIP_TOP_BOTTOM,
    5: PILImage.Transpose.TRANSPOSE,
    6: PILImage.Transpose.ROTATE_270,
    7: PILImage.Transpose.TRANSVERSE,
    8: PILImage.Transpose.ROTATE_90,
}


def _read_orientation(raw: PILImage.Image) -> int:
    try:
        exif = raw.getexif()
        return int(exif.get(0x0112, 1)) if exif else 1
    except Exception:
        return 1


def read_display_pixel_size(path: Path) -> tuple[int, int]:
    """Read upright source dimensions from an image header without decoding."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", PILImage.DecompressionBombWarning)
        try:
            with PILImage.open(path) as raw:
                width, height = raw.size
                if width * height > MAX_IMAGE_PIXELS:
                    raise MediaError(
                        f"image is too large to decode: {width}x{height} pixels "
                        f"exceeds the {MAX_IMAGE_PIXELS} pixel limit"
                    )
                orientation = _read_orientation(raw)
        except PILImage.DecompressionBombWarning as exc:
            raise MediaError(f"image exceeds safe decode limits: {exc}") from exc
        except MediaError:
            raise
        except Exception as exc:
            raise MediaError(f"cannot read image dimensions: {exc}") from exc
    if orientation in {5, 6, 7, 8}:
        width, height = height, width
    return max(0, int(width)), max(0, int(height))


def load_display_image(
    path: Path,
    max_width: int | None = None,
    max_height: int | None = None,
    *,
    draft: bool = True,
) -> PILImage.Image:
    """Load an image safely and downscale to a sensible display size.

    Pixel limits are derived from the terminal cell size (not hardcoded
    pixels). Defaults to the inline image box. Raises MediaError on failure.

    JPEGs are decoded with ``Image.draft()`` so pixel data is read near the
    requested size instead of at full resolution; EXIF orientation is
    applied afterwards (the draft box is swapped for quarter-turn
    orientations, which exchange width and height).  ``draft=False`` (and
    every non-JPEG format) keeps the pre-fix behavior: full decode first,
    then downscale — that is what the full-quality photo popup uses.
    """
    if max_width is None or max_height is None:
        max_width, max_height = inline_image_max_px()
    box_w, box_h = max(1, int(max_width)), max(1, int(max_height))
    with _DECODE_SLOTS, warnings.catch_warnings():
        warnings.simplefilter("error", PILImage.DecompressionBombWarning)
        try:
            with PILImage.open(path) as raw:
                # Check dimensions BEFORE load() to reject huge images early.
                width, height = raw.size
                if width * height > MAX_IMAGE_PIXELS:
                    raise MediaError(
                        f"image is too large to decode: {width}x{height} pixels "
                        f"exceeds the {MAX_IMAGE_PIXELS} pixel limit"
                    )
                orientation = _read_orientation(raw)
                # Quarter turns (5-8) swap the displayed width and height, so
                # the box for the raw, untransposed pixels is swapped too.
                box = (box_h, box_w) if orientation >= 5 else (box_w, box_h)
                if draft and raw.format == "JPEG":
                    # Draft only reduces the decode scale; the mode is kept
                    # unchanged (alpha- and CMYK-safe).  A second draft call
                    # (thumbnail's internal one) is a no-op after this.
                    raw.draft(None, box)
                    raw.thumbnail(box, PILImage.Resampling.LANCZOS)
                    img = raw.copy()
                else:
                    # Full decode first, then downscale.  Loading first also
                    # makes thumbnail's internal draft a no-op.
                    raw.load()
                    img = raw.copy()
                    img.thumbnail(box, PILImage.Resampling.LANCZOS)
        except PILImage.DecompressionBombWarning as exc:
            raise MediaError(f"image exceeds safe decode limits: {exc}") from exc
        except MediaError:
            raise
        except Exception as exc:
            raise MediaError(f"cannot decode image: {exc}") from exc
    method = _TRANSPOSE_MAP.get(orientation)
    if method is not None:
        img = img.transpose(method)
    return img


def format_duration(seconds: float) -> str:
    """Format seconds as m:ss for the video hint line."""
    total = max(0, int(round(seconds)))
    minutes, secs = divmod(total, 60)
    return f"{minutes}:{secs:02d}"


def mpv_available() -> bool:
    return shutil.which("mpv") is not None


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def build_mpv_args(
    path: Path,
    *,
    loop: bool,
    kitty_graphics: bool,
    input_conf_path: Path | None = None,
    start_position: float = 0.0,
    native_window: bool = False,
) -> list[str]:
    """Build the mpv argument list; always a list, never a shell string.

    Includes a private --input-conf binding ESC and q to quit,
    --load-scripts=no and --autoload-files=no, and -- before the
    path so filenames starting with - are not parsed as options.

    When ``native_window=True`` (used on Windows where terminal Sixel/TCT
    playback is choppy), mpv opens its hardware-accelerated GPU window
    directly at full frame rate and native resolution instead of ``--vo=tct``.
    """
    exe = "mpv"
    if native_window and os.name == "nt":
        exe = shutil.which("mpv.exe") or "mpv"
    args = [
        exe,
        "--no-config",
        "--ytdl=no",
        "--load-scripts=no",
        "--autoload-files=no",
    ]
    if native_window:
        args.extend(
            [
                "--force-window=yes",
                "--no-terminal",
                "--ontop",
                "--autofit=65%x65%",
                "--title=m-tui",
            ]
        )
        if not loop:
            args.append("--keep-open=yes")
    else:
        args.append(f"--vo={'kitty' if kitty_graphics else 'tct'}")
    if input_conf_path is not None:
        args.append(f"--input-conf={input_conf_path}")
    if loop:
        args.append("--loop-file=inf")
    if start_position > 0:
        args.append(f"--start={max(0.0, start_position):.3f}")
    args.append("--")
    args.append(str(path))
    return args


def write_mpv_input_conf(directory: Path) -> Path:
    """Write a private mpv input.conf binding ESC and q to quit."""
    directory.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    conf = directory / "mpv-input.conf"
    conf.write_text("ESC quit\nq quit\n", encoding="utf-8")
    try:
        os.chmod(conf, 0o600)
    except OSError:
        pass
    return conf


def _load_libc() -> object | None:
    """glibc handle for malloc_trim, or None on other platforms/libcs."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL("libc.so.6")
        # gnu_get_libc_version exists only on glibc (not musl & co).
        libc.gnu_get_libc_version
        libc.malloc_trim.argtypes = [ctypes.c_size_t]
        libc.malloc_trim.restype = ctypes.c_int
        return libc
    except Exception:
        return None


def _load_win32_kernel32() -> object | None:
    """kernel32 handle for Windows heap compaction / working-set trim."""
    if os.name != "nt":
        return None
    try:
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.GetProcessHeap.argtypes = []
        kernel32.GetProcessHeap.restype = wintypes.HANDLE
        kernel32.HeapCompact.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.HeapCompact.restype = ctypes.c_size_t
        kernel32.SetProcessWorkingSetSize.argtypes = [
            wintypes.HANDLE,
            ctypes.c_size_t,
            ctypes.c_size_t,
        ]
        kernel32.SetProcessWorkingSetSize.restype = wintypes.BOOL
        return kernel32
    except Exception:
        return None


_LIBC = _load_libc()
_WIN32_KERNEL32 = _load_win32_kernel32()
_WIN32_SIZE_T_MAX = ctypes.c_size_t(-1)


def malloc_trim() -> None:
    """Return freed heap pages to the OS on Linux (glibc) and Windows.

    Python's allocator holds freed arenas, so evicted photo decodes do not
    show up as lower RSS until the OS/C library reclaims the pages.  Call
    off the UI thread, rate-limited by the caller.
    """
    if _LIBC is not None:
        try:
            _LIBC.malloc_trim(0)
        except Exception:
            pass
        return
    if _WIN32_KERNEL32 is not None:
        try:
            heap = _WIN32_KERNEL32.GetProcessHeap()
            if heap:
                _WIN32_KERNEL32.HeapCompact(heap, 0)
            proc = _WIN32_KERNEL32.GetCurrentProcess()
            if proc:
                _WIN32_KERNEL32.SetProcessWorkingSetSize(
                    proc, _WIN32_SIZE_T_MAX, _WIN32_SIZE_T_MAX
                )
        except Exception:
            pass


async def run_off_ui(func, *args, **kwargs):
    """Run a blocking callable in a thread so the UI never stalls."""
    return await asyncio.to_thread(func, *args, **kwargs)
