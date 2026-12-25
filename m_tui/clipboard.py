"""Pure, UI-free clipboard reading and pasted-path handling.

This module reads the system clipboard via ``wl-paste`` (Wayland) or
``xclip`` (X11), selects the best MIME type, parses pasted file paths, and
stores pasted images in a private temporary directory. No real clipboard
tools are invoked during tests; runners and executables are injected.
"""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from .actions import MAX_UPLOAD_BYTES

CLIPBOARD_TIMEOUT_SECONDS = 3.0
MAX_CLIPBOARD_BYTES = MAX_UPLOAD_BYTES + 4096
TEMP_DIR_PREFIX = "m-tui-paste-"
TEMP_OWNER_FILE = ".m-tui-paste-owner"
IMAGE_MIME_PREFERENCE = ("image/png", "image/jpeg", "image/webp", "image/gif")

_STDERR_CAP_BYTES = 8192
_OWNER_PID_READ_BYTES = 64


@dataclass(frozen=True, slots=True)
class ClipboardRunResult:
    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""
    timed_out: bool = False
    not_found: bool = False
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class ClipboardContent:
    kind: Literal["files", "image", "text", "empty", "unavailable", "error"]
    paths: tuple[Path, ...] = ()
    image_bytes: bytes = b""
    mime_type: str = ""
    text: str = ""
    error: str = ""


def run_clipboard_command(
    argv: Sequence[str],
    *,
    timeout: float = CLIPBOARD_TIMEOUT_SECONDS,
    max_bytes: int = MAX_CLIPBOARD_BYTES,
) -> ClipboardRunResult:
    """Run a clipboard helper with a wall-clock timeout and a stdout cap."""
    try:
        proc = subprocess.Popen(
            list(argv),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            shell=False,
        )
    except FileNotFoundError:
        return ClipboardRunResult(returncode=127, not_found=True)

    assert proc.stdout is not None
    assert proc.stderr is not None

    deadline = time.monotonic() + timeout
    stdout_chunks: list[bytes] = []
    stdout_total = 0
    truncated = False
    timed_out = False
    lock = threading.Lock()
    stdout_done = threading.Event()

    def _read_stdout() -> None:
        nonlocal stdout_total, truncated
        try:
            while True:
                chunk = proc.stdout.read(min(65536, max_bytes + 1 - stdout_total))
                if not chunk:
                    break
                with lock:
                    stdout_chunks.append(chunk)
                    stdout_total += len(chunk)
                    if stdout_total > max_bytes:
                        truncated = True
                        break
        except (OSError, ValueError):
            pass
        finally:
            stdout_done.set()

    reader = threading.Thread(target=_read_stdout, daemon=True)
    reader.start()

    # Drain stderr concurrently so a verbose helper cannot block on a full
    # stderr pipe while we are still reading stdout.
    stderr_chunks: list[bytes] = []

    def _read_stderr() -> None:
        try:
            remaining = _STDERR_CAP_BYTES
            while remaining > 0:
                chunk = proc.stderr.read(min(65536, remaining))
                if not chunk:
                    break
                stderr_chunks.append(chunk)
                remaining -= len(chunk)
        except (OSError, ValueError):
            pass

    stderr_reader = threading.Thread(target=_read_stderr, daemon=True)
    stderr_reader.start()

    while True:
        remaining_time = deadline - time.monotonic()
        if remaining_time <= 0:
            timed_out = True
            break
        if stdout_done.wait(timeout=min(remaining_time, 0.05)):
            break
        if proc.poll() is not None and stdout_done.is_set():
            break

    if timed_out or truncated:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            pass
        except OSError:
            pass
    else:
        try:
            proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5.0)
            except (subprocess.TimeoutExpired, OSError):
                pass

    stdout_done.wait(timeout=1.0)
    stderr_reader.join(timeout=1.0)

    with lock:
        stdout_data = b"".join(stdout_chunks)
    stderr_data = b"".join(stderr_chunks)

    if truncated:
        return ClipboardRunResult(returncode=0, stdout=b"", truncated=True)
    if timed_out:
        return ClipboardRunResult(returncode=-1, timed_out=True)
    return ClipboardRunResult(
        returncode=proc.returncode if proc.returncode is not None else 0,
        stdout=stdout_data,
        stderr=stderr_data,
    )


def select_clipboard_backend(
    environ: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> str | None:
    """Return the available clipboard helper name, or None."""
    env = environ if environ is not None else os.environ
    if env.get("WAYLAND_DISPLAY") and which("wl-paste"):
        return "wl-paste"
    if env.get("DISPLAY") and which("xclip"):
        return "xclip"
    return None


def _is_windows_drive_path(value: str) -> bool:
    return (
        len(value) >= 3
        and value[0].isalpha()
        and value[1] == ":"
        and value[2] in ("\\", "/")
    )


def _decode_file_uri(raw_uri: str) -> Path | None:
    if not raw_uri.casefold().startswith("file://"):
        return None
    if os.name == "nt":
        rest = raw_uri[7:]
        if rest.casefold().startswith("localhost"):
            after = rest[9:]
            if after.startswith("/") or _is_windows_drive_path(after):
                rest = after
        decoded = urllib.parse.unquote(rest)
        if "\x00" in decoded:
            return None
        if len(decoded) >= 4 and decoded[0] == "/" and _is_windows_drive_path(decoded[1:]):
            decoded = decoded[1:]
        if _is_windows_drive_path(decoded) or decoded.startswith("/"):
            return Path(os.path.abspath(decoded))
        return None
    parsed = urllib.parse.urlsplit(raw_uri)
    if parsed.netloc not in ("", "localhost"):
        return None
    decoded = urllib.parse.unquote(parsed.path)
    if not decoded.startswith("/") or "\x00" in decoded:
        return None
    return Path(os.path.abspath(decoded))


def parse_uri_list(raw: bytes, *, gnome_format: bool = False) -> list[Path]:
    """Parse a text/uri-list (or x-special/gnome-copied-files) payload."""
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if gnome_format:
        for line in lines:
            stripped = line.strip()
            if stripped:
                if stripped in ("copy", "cut"):
                    lines = lines[lines.index(line) + 1:]
                break
    paths: list[Path] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        path = _decode_file_uri(stripped)
        if path is not None:
            paths.append(path)
    return paths


def _canonical_image_mime(mime: str) -> str:
    lowered = mime.strip().casefold()
    if lowered == "image/jpg":
        return "image/jpeg"
    return lowered


_WIN_REGISTERED_IMAGE_FORMATS: tuple[tuple[str, str], ...] = (
    ("PNG", "image/png"),
    ("image/png", "image/png"),
    ("image/jpeg", "image/jpeg"),
    ("JFIF", "image/jpeg"),
    ("image/webp", "image/webp"),
    ("image/gif", "image/gif"),
)

_WIN_TERMINAL_WINDOW_CLASSES = frozenset(
    {
        "CASCADIA_HOSTING_WINDOW_CLASS",
        "ConsoleWindowClass",
        "org.wezfurlong.wezterm",
        "Alacritty",
        "mintty",
        "VirtualConsoleClass",
        "Window Class",
    }
)

_win_image_format_ids_cache: tuple[tuple[int, str], ...] | None = None
_win_ancestor_pids_cache: frozenset[int] | None = None


def _windows_image_format_ids() -> tuple[tuple[int, str], ...]:
    """Return cached (clipboard_format_id, canonical_mime) pairs on Windows."""
    global _win_image_format_ids_cache
    if _win_image_format_ids_cache is not None:
        return _win_image_format_ids_cache
    if os.name != "nt":
        _win_image_format_ids_cache = ()
        return ()
    import ctypes

    user32 = ctypes.windll.user32
    user32.RegisterClipboardFormatW.argtypes = [ctypes.c_wchar_p]
    user32.RegisterClipboardFormatW.restype = ctypes.c_uint
    found: list[tuple[int, str]] = []
    seen_ids: set[int] = set()
    for name, mime in _WIN_REGISTERED_IMAGE_FORMATS:
        fmt_id = int(user32.RegisterClipboardFormatW(name))
        if fmt_id and fmt_id not in seen_ids:
            seen_ids.add(fmt_id)
            found.append((fmt_id, mime))
    _win_image_format_ids_cache = tuple(found)
    return _win_image_format_ids_cache


def _windows_ancestor_pids() -> frozenset[int]:
    """Return cached set of current process and ancestor PIDs on Windows."""
    global _win_ancestor_pids_cache
    if _win_ancestor_pids_cache is not None:
        return _win_ancestor_pids_cache
    if os.name != "nt":
        _win_ancestor_pids_cache = frozenset()
        return _win_ancestor_pids_cache
    import ctypes
    from ctypes import wintypes

    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    MAX_PATH = 260

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * MAX_PATH),
        ]

    parent_map: dict[int, int] = {}
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap and snap != INVALID_HANDLE_VALUE:
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
                while True:
                    parent_map[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
                    if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                        break
        finally:
            kernel32.CloseHandle(snap)

    ancestors: set[int] = set()
    cur = os.getpid()
    while cur and cur not in ancestors and len(ancestors) < 32:
        ancestors.add(cur)
        cur = parent_map.get(cur, 0)
    _win_ancestor_pids_cache = frozenset(ancestors)
    return _win_ancestor_pids_cache


def windows_clipboard_has_image() -> bool:
    """Lock-free check whether the Windows clipboard currently holds an image."""
    if os.name != "nt":
        return False
    import ctypes

    user32 = ctypes.windll.user32
    # CF_BITMAP (2), CF_DIB (8), CF_DIBV5 (17)
    for fmt_id in (2, 8, 17):
        if user32.IsClipboardFormatAvailable(fmt_id):
            return True
    for fmt_id, _ in _windows_image_format_ids():
        if user32.IsClipboardFormatAvailable(fmt_id):
            return True
    return False


def windows_clipboard_has_non_text_media() -> bool:
    """Lock-free check for Windows clipboard images/files with no plain text.

    Windows Terminal's default Ctrl+V action only pastes CF_UNICODETEXT and
    silently drops Ctrl+V when the clipboard holds only an image (PrtSc,
    Win+Shift+S, browser Copy Image) or Explorer files (CF_HDROP).
    """
    if os.name != "nt":
        return False
    import ctypes

    user32 = ctypes.windll.user32
    CF_UNICODETEXT = 13
    CF_HDROP = 15
    if user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
        return False
    if user32.IsClipboardFormatAvailable(CF_HDROP):
        return True
    return windows_clipboard_has_image()


def is_windows_ctrl_v_pressed() -> bool:
    """Return True iff Ctrl+V (without Alt/Win) is currently held on Windows."""
    if os.name != "nt":
        return False
    import ctypes

    user32 = ctypes.windll.user32
    VK_CONTROL = 0x11
    VK_MENU = 0x12
    VK_V = 0x56
    VK_LWIN = 0x5B
    VK_RWIN = 0x5C
    if not (user32.GetAsyncKeyState(VK_CONTROL) & 0x8000):
        return False
    if not (user32.GetAsyncKeyState(VK_V) & 0x8000):
        return False
    if user32.GetAsyncKeyState(VK_MENU) & 0x8000:
        return False
    if (user32.GetAsyncKeyState(VK_LWIN) & 0x8000) or (
        user32.GetAsyncKeyState(VK_RWIN) & 0x8000
    ):
        return False
    return True


def is_windows_terminal_foreground() -> bool:
    """Return True iff the foreground Windows window hosts this terminal."""
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return False
    console_hwnd = kernel32.GetConsoleWindow()
    if console_hwnd and hwnd == console_hwnd:
        return True
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if pid.value and int(pid.value) in _windows_ancestor_pids():
        return True
    buf = ctypes.create_unicode_buffer(128)
    length = user32.GetClassNameW(hwnd, buf, 128)
    if length and buf.value in _WIN_TERMINAL_WINDOW_CLASSES:
        return True
    return False


def _encode_pil_image_for_clipboard(img) -> tuple[bytes, str] | None:
    """Encode a PIL image to PNG (or JPEG fallback if > 16 MiB)."""
    import io

    # Windows GDI 32-bit BI_RGB bitmaps (e.g. PrtSc) often leave the unused
    # 4th byte as 0; drop an all-zero alpha channel so the image isn't blank.
    if img.mode == "RGBA":
        try:
            _min_a, max_a = img.getchannel("A").getextrema()
            if max_a == 0:
                img = img.convert("RGB")
        except Exception:
            pass
    elif img.mode not in ("RGB", "L", "LA", "P"):
        img = img.convert("RGB")

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    data = buf.getvalue()
    if data and len(data) <= MAX_UPLOAD_BYTES:
        return data, "image/png"
    if data:
        # Huge multi-monitor lossless screenshot: fall back to high-quality JPEG.
        jpg_buf = io.BytesIO()
        img.convert("RGB").save(jpg_buf, format="JPEG", quality=92, optimize=True)
        jpg_data = jpg_buf.getvalue()
        if jpg_data and len(jpg_data) <= MAX_UPLOAD_BYTES:
            return jpg_data, "image/jpeg"
    return None


def _dib_to_image_bytes(dib_data: bytes) -> tuple[bytes, str] | None:
    """Decode raw Windows CF_DIB / CF_DIBV5 bytes into PNG (or JPEG) bytes."""
    import io

    if not dib_data or len(dib_data) < 16:
        return None
    header_size = int.from_bytes(dib_data[0:4], "little")
    if header_size < 12 or header_size > len(dib_data):
        return None
    color_table = 0
    extra_masks = 0
    if header_size == 12:
        bit_count = int.from_bytes(dib_data[10:12], "little")
        if bit_count <= 8:
            color_table = (1 << bit_count) * 3
    elif header_size >= 40:
        bit_count = int.from_bytes(dib_data[14:16], "little")
        compression = int.from_bytes(dib_data[16:20], "little")
        clr_used = int.from_bytes(dib_data[32:36], "little")
        if clr_used > 0:
            color_table = clr_used * 4
        elif bit_count <= 8:
            color_table = (1 << bit_count) * 4
        if header_size == 40 and compression == 3:
            extra_masks = 12
        elif header_size == 40 and compression == 6:
            extra_masks = 16
    pixel_offset = 14 + header_size + color_table + extra_masks
    file_size = 14 + len(dib_data)
    bmp_header = (
        b"BM"
        + file_size.to_bytes(4, "little")
        + b"\x00\x00\x00\x00"
        + pixel_offset.to_bytes(4, "little")
    )
    try:
        from PIL import Image as PILImage

        with PILImage.open(io.BytesIO(bmp_header + dib_data)) as img:
            img.load()
            return _encode_pil_image_for_clipboard(img)
    except Exception:
        return None


def _read_windows_clipboard(*, prefer_image: bool = False) -> ClipboardContent:
    """Read copied files, text, or images natively from the Windows clipboard."""
    import win32clipboard

    opened = False
    for attempt in range(6):
        try:
            win32clipboard.OpenClipboard()
            opened = True
            break
        except Exception:
            if attempt < 5:
                time.sleep(0.025)
    if not opened:
        return ClipboardContent(kind="error", error="Could not open Windows clipboard.")

    has_dib = False
    dib_raw: bytes | None = None
    fallback_text: str | None = None
    try:
        # 1. Explorer file copy (CF_HDROP)
        if win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_HDROP):
            raw_files = win32clipboard.GetClipboardData(win32clipboard.CF_HDROP)
            paths = tuple(
                Path(os.path.abspath(str(p)))
                for p in (raw_files or ())
                if p and "\x00" not in str(p)
            )
            if paths:
                return ClipboardContent(kind="files", paths=paths)

        has_text = bool(
            win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_UNICODETEXT)
        )
        direct_img_fmt: tuple[int, str] | None = None
        for fmt_id, mime in _windows_image_format_ids():
            if win32clipboard.IsClipboardFormatAvailable(fmt_id):
                direct_img_fmt = (fmt_id, mime)
                break
        has_dib = bool(
            win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_DIB)
            or win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_DIBV5)
            or win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_BITMAP)
        )
        has_image = direct_img_fmt is not None or has_dib

        if has_text:
            try:
                text = win32clipboard.GetClipboardData(win32clipboard.CF_UNICODETEXT)
                if isinstance(text, str) and len(text) > 0:
                    fallback_text = text
            except Exception:
                fallback_text = None

        # 2. Both plain text and image offered: prefer non-empty text (office
        # apps) unless the caller explicitly requested image-first paste (Alt+V).
        if (
            not prefer_image
            and fallback_text is not None
            and has_image
            and fallback_text.strip()
        ):
            return ClipboardContent(kind="text", text=fallback_text)

        # 3. Direct encoded image format (PNG/JPEG/WebP/GIF) if present.
        if direct_img_fmt is not None:
            fmt_id, mime = direct_img_fmt
            try:
                raw_img = win32clipboard.GetClipboardData(fmt_id)
            except Exception:
                raw_img = None
            if isinstance(raw_img, (bytes, bytearray, memoryview)):
                data = bytes(raw_img)
                if len(data) > MAX_UPLOAD_BYTES:
                    return ClipboardContent(
                        kind="error", error="Clipboard image exceeds the 16 MiB limit."
                    )
                if data:
                    return ClipboardContent(
                        kind="image", image_bytes=data, mime_type=mime
                    )

        # 4. Snapshot raw CF_DIB / CF_DIBV5 bytes while we hold the lock so
        # decoding works even if ImageGrab hits clipboard contention later.
        if has_dib:
            for dib_fmt in (win32clipboard.CF_DIB, win32clipboard.CF_DIBV5):
                if win32clipboard.IsClipboardFormatAvailable(dib_fmt):
                    try:
                        raw = win32clipboard.GetClipboardData(dib_fmt)
                        if isinstance(raw, (bytes, bytearray, memoryview)) and raw:
                            dib_raw = bytes(raw)
                            break
                    except Exception:
                        continue

        # 5. Plain text when no image is present.
        if fallback_text is not None and not has_image:
            return ClipboardContent(kind="text", text=fallback_text)
    except Exception:
        return ClipboardContent(kind="error", error="Failed to read Windows clipboard.")
    finally:
        try:
            win32clipboard.CloseClipboard()
        except Exception:
            pass

    # 6. DIB / screenshot image: try Pillow ImageGrab first (handles CF_DIBV5
    # alpha and CF_BITMAP via Win32 GDI), then our direct CF_DIB BMP decoder.
    if has_dib:
        try:
            from PIL import Image as PILImage, ImageGrab

            grabbed = ImageGrab.grabclipboard()
            if isinstance(grabbed, PILImage.Image):
                encoded = _encode_pil_image_for_clipboard(grabbed)
                if encoded is None:
                    return ClipboardContent(
                        kind="error", error="Clipboard image exceeds the 16 MiB limit."
                    )
                data, mime = encoded
                return ClipboardContent(
                    kind="image", image_bytes=data, mime_type=mime
                )
            if isinstance(grabbed, list):
                paths = tuple(
                    Path(os.path.abspath(str(p)))
                    for p in grabbed
                    if p and "\x00" not in str(p)
                )
                if paths:
                    return ClipboardContent(kind="files", paths=paths)
        except Exception:
            pass
        if dib_raw is not None:
            encoded = _dib_to_image_bytes(dib_raw)
            if encoded is not None:
                data, mime = encoded
                return ClipboardContent(
                    kind="image", image_bytes=data, mime_type=mime
                )
            return ClipboardContent(
                kind="error", error="Clipboard image could not be decoded or exceeds 16 MiB."
            )

    if fallback_text is not None:
        return ClipboardContent(kind="text", text=fallback_text)
    return ClipboardContent(kind="empty")


def read_clipboard(
    *,
    runner: Callable[..., ClipboardRunResult] | None = None,
    environ: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] | None = None,
    timeout: float = CLIPBOARD_TIMEOUT_SECONDS,
    max_bytes: int = MAX_CLIPBOARD_BYTES,
    prefer_image: bool = False,
) -> ClipboardContent:
    """Read the clipboard and classify its content."""
    if os.name == "nt" and runner is None and environ is None and which is None:
        return _read_windows_clipboard(prefer_image=prefer_image)
    backend = select_clipboard_backend(
        environ=environ, which=which or shutil.which
    )
    if backend is None:
        return ClipboardContent(kind="unavailable")

    run = runner or run_clipboard_command

    def _list_argv() -> list[str]:
        if backend == "wl-paste":
            return ["wl-paste", "--list-types"]
        return ["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"]

    def _read_argv(mime: str) -> list[str]:
        if backend == "wl-paste":
            return ["wl-paste", "--no-newline", "--type", mime]
        return ["xclip", "-selection", "clipboard", "-t", mime, "-o"]

    def _run(argv: list[str]) -> ClipboardRunResult:
        return run(argv, timeout=timeout, max_bytes=max_bytes)

    list_res = _run(_list_argv())
    if list_res.not_found:
        return ClipboardContent(kind="unavailable")
    if list_res.timed_out:
        return ClipboardContent(kind="error", error="Clipboard read timed out.")
    if list_res.returncode != 0:
        return ClipboardContent(kind="empty")

    listed = [
        line.strip()
        for line in list_res.stdout.decode("utf-8", errors="replace").splitlines()
        if line.strip()
    ]
    if not listed:
        return ClipboardContent(kind="empty")

    # Normalized MIME map: lowercase stripped -> exact listed token (first wins).
    mime_map: dict[str, str] = {}
    for token in listed:
        key = token.strip().casefold()
        if key not in mime_map:
            mime_map[key] = token

    timeout_error = ClipboardContent(kind="error", error="Clipboard read timed out.")

    # 1. File list: prefer x-special/gnome-copied-files, then text/uri-list.
    file_mimes: list[tuple[str, bool]] = []
    if "x-special/gnome-copied-files" in mime_map:
        file_mimes.append((mime_map["x-special/gnome-copied-files"], True))
    if "text/uri-list" in mime_map:
        file_mimes.append((mime_map["text/uri-list"], False))
    for token, gnome in file_mimes:
        res = _run(_read_argv(token))
        if res.not_found:
            return ClipboardContent(kind="unavailable")
        if res.timed_out:
            return timeout_error
        if res.returncode == 0 and res.stdout:
            paths = parse_uri_list(res.stdout, gnome_format=gnome)
            if paths:
                return ClipboardContent(kind="files", paths=tuple(paths))

    # 2. Identify available image MIME.
    image_mime: str | None = None
    canonical_image: str = ""
    for preferred in IMAGE_MIME_PREFERENCE:
        if preferred in mime_map:
            image_mime = mime_map[preferred]
            canonical_image = preferred
            break
    if image_mime is None and "image/jpg" in mime_map:
        image_mime = mime_map["image/jpg"]
        canonical_image = "image/jpeg"

    # 3. Identify available plain text MIME (not text/html).
    text_mime: str | None = None
    for candidate in ("text/plain;charset=utf-8", "text/plain"):
        if candidate in mime_map:
            text_mime = mime_map[candidate]
            break
    if text_mime is None:
        for key, token in mime_map.items():
            if key.startswith("text/plain;"):
                text_mime = token
                break
    if text_mime is None:
        for candidate in ("utf8_string", "string", "text"):
            if candidate in mime_map:
                text_mime = mime_map[candidate]
                break

    # 4. Both plain text and image offered: prefer text (office apps) unless
    # the caller explicitly requested image-first paste (Alt+V).
    if not prefer_image and text_mime is not None and image_mime is not None:
        res = _run(_read_argv(text_mime))
        if res.not_found:
            return ClipboardContent(kind="unavailable")
        if res.timed_out:
            return timeout_error
        if res.returncode == 0 and res.stdout:
            text = res.stdout.decode("utf-8", errors="replace")
            if len(text) > 0:
                return ClipboardContent(kind="text", text=text)
        # Fall through to image.

    # 5. Image MIME offered (including text/html + image from browsers).
    if image_mime is not None:
        res = _run(_read_argv(image_mime))
        if res.not_found:
            return ClipboardContent(kind="unavailable")
        if res.timed_out:
            return timeout_error
        if res.truncated or len(res.stdout) > MAX_UPLOAD_BYTES:
            return ClipboardContent(
                kind="error", error="Clipboard image exceeds the 16 MiB limit."
            )
        if res.returncode == 0 and res.stdout:
            return ClipboardContent(
                kind="image",
                image_bytes=res.stdout,
                mime_type=canonical_image,
            )

    # 6. Plain text MIME offered.
    if text_mime is not None:
        res = _run(_read_argv(text_mime))
        if res.not_found:
            return ClipboardContent(kind="unavailable")
        if res.timed_out:
            return timeout_error
        if res.truncated:
            return ClipboardContent(
                kind="error", error="Clipboard text exceeds the size limit."
            )
        if res.returncode == 0:
            text = res.stdout.decode("utf-8", errors="replace")
            if not text:
                return ClipboardContent(kind="empty")
            return ClipboardContent(kind="text", text=text)

    # 7. Otherwise empty.
    return ClipboardContent(kind="empty")


def parse_pasted_file_paths(
    text: str, *, home: Path | None = None
) -> list[Path] | None:
    """Return resolved Paths only if the whole text is existing regular files."""
    stripped = text.strip()
    if not stripped:
        return None
    home_dir = home if home is not None else Path.home()

    def _decode_candidate(token: str) -> Path | None:
        if not token or "\x00" in token:
            return None
        if token.casefold().startswith("file://"):
            return _decode_file_uri(token)
        if token.startswith("~/") or (os.name == "nt" and token.startswith("~\\")):
            return Path(os.path.abspath(home_dir / token[2:]))
        if token.startswith("/") or (os.name == "nt" and _is_windows_drive_path(token)):
            return Path(os.path.abspath(token))
        return None

    def _tokenize_line(line: str) -> list[Path] | None:
        modes = (False, True) if os.name == "nt" else (True,)
        for posix in modes:
            try:
                tokens = shlex.split(line, posix=posix)
            except ValueError:
                continue
            if not tokens:
                continue
            resolved: list[Path] = []
            ok = True
            for tok in tokens:
                if not posix and len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"'):
                    tok = tok[1:-1]
                p = _decode_candidate(tok)
                if p is None or not _is_existing_regular_file(p):
                    ok = False
                    break
                resolved.append(p)
            if ok and resolved:
                return resolved
        return None

    def _is_existing_regular_file(path: Path) -> bool:
        try:
            return stat.S_ISREG(path.stat().st_mode)
        except OSError:
            return False

    has_newline = "\n" in stripped or "\r" in stripped

    if not has_newline:
        # Fast path: single-line text, try the whole string as one path.
        candidate = _decode_candidate(stripped)
        if candidate is not None and _is_existing_regular_file(candidate):
            return [candidate]

    if has_newline:
        lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
        paths: list[Path] = []
        for line in lines:
            candidate = _decode_candidate(line)
            if candidate is not None and _is_existing_regular_file(candidate):
                paths.append(candidate)
                continue
            line_paths = _tokenize_line(line)
            if line_paths is None:
                return None
            paths.extend(line_paths)
        return paths if paths else None

    # Single-line tokenized path.
    return _tokenize_line(stripped)


def _read_first_bytes(path: Path, count: int) -> bytes | None:
    try:
        with path.open("rb") as stream:
            return stream.read(count)
    except OSError:
        return None


def is_f3_image_file(path: Path) -> bool:
    """True iff the file starts with JPEG or PNG magic bytes."""
    head = _read_first_bytes(path, 12)
    if head is None:
        return False
    return head.startswith(b"\xff\xd8\xff") or head.startswith(b"\x89PNG\r\n\x1a\n")


def is_previewable_image_file(path: Path) -> bool:
    """True iff the file starts with JPEG, PNG, GIF, or WebP magic bytes."""
    head = _read_first_bytes(path, 12)
    if head is None:
        return False
    if head.startswith(b"\xff\xd8\xff"):
        return True
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if head.startswith(b"GIF87a") or head.startswith(b"GIF89a"):
        return True
    if len(head) >= 12 and head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return True
    return False


def extension_for_image(mime_type: str, data: bytes = b"") -> str:
    """Return the file extension for an image, sniffing magic bytes first."""
    if data:
        if data.startswith(b"\xff\xd8\xff"):
            return ".jpg"
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return ".png"
        if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
            return ".gif"
        if len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            return ".webp"
    lowered = mime_type.strip().casefold()
    if lowered in ("image/jpeg", "image/jpg"):
        return ".jpg"
    if lowered == "image/png":
        return ".png"
    if lowered == "image/webp":
        return ".webp"
    if lowered == "image/gif":
        return ".gif"
    return ".png"


class ClipboardTempStore:
    """Private temp-dir storage for pasted image files."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self._base_dir = base_dir
        self._dir: Path | None = None
        self._files: set[Path] = set()
        self._counter = 0

    def _ensure_dir(self) -> Path:
        if self._dir is None:
            d = Path(tempfile.mkdtemp(prefix=TEMP_DIR_PREFIX, dir=self._base_dir))
            if os.name == "nt":
                from .privacy import restrict_windows_access

                restrict_windows_access(d, directory=True)
            else:
                os.chmod(d, 0o700)
            owner_path = d / TEMP_OWNER_FILE
            fd = os.open(
                owner_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            try:
                os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            finally:
                os.close(fd)
            self._dir = d
        return self._dir

    def write_image(self, data: bytes, mime_type: str) -> Path:
        directory = self._ensure_dir()
        self._counter += 1
        ext = extension_for_image(mime_type, data)
        name = f"pasted-{self._counter}{ext}"
        path = directory / name
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        if os.name != "nt":
            os.chmod(path, 0o600)
        self._files.add(path)
        return path

    def owns(self, path: Path) -> bool:
        return path in self._files

    def delete_file(self, path: Path) -> None:
        if path not in self._files:
            return
        try:
            path.unlink()
        except OSError:
            pass
        self._files.discard(path)

    def cleanup(self) -> None:
        for path in list(self._files):
            try:
                path.unlink()
            except OSError:
                pass
        self._files.clear()
        if self._dir is not None:
            owner_path = self._dir / TEMP_OWNER_FILE
            try:
                owner_path.unlink()
            except OSError:
                pass
            try:
                self._dir.rmdir()
            except OSError:
                pass
            self._dir = None


def _default_pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            # ERROR_ACCESS_DENIED (5) means the process exists.
            return ctypes.get_last_error() == 5
        try:
            code = wintypes.DWORD(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def cleanup_stale_temp_dirs(
    base_dir: Path | None = None,
    *,
    is_pid_alive: Callable[[int], bool] | None = None,
) -> int:
    """Remove stale m-tui paste temp dirs owned by dead processes."""
    base = base_dir if base_dir is not None else Path(tempfile.gettempdir())
    pid_alive = is_pid_alive if is_pid_alive is not None else _default_pid_alive
    my_pid = os.getpid()
    my_uid = os.getuid() if hasattr(os, "getuid") else None
    removed = 0

    try:
        entries = list(base.iterdir())
    except OSError:
        return 0

    for entry in entries:
        if not entry.name.startswith(TEMP_DIR_PREFIX):
            continue
        try:
            st = os.lstat(entry)
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue
        if my_uid is not None and st.st_uid != my_uid:
            continue

        owner_path = entry / TEMP_OWNER_FILE
        try:
            ost = os.lstat(owner_path)
        except OSError:
            continue
        if not stat.S_ISREG(ost.st_mode):
            continue
        if my_uid is not None and ost.st_uid != my_uid:
            continue

        try:
            with owner_path.open("rb") as stream:
                raw_pid = stream.read(_OWNER_PID_READ_BYTES)
        except OSError:
            continue
        try:
            pid = int(raw_pid.decode("ascii").strip())
        except (ValueError, UnicodeDecodeError):
            continue
        if pid <= 0:
            continue
        if pid == my_pid or pid_alive(pid):
            continue

        # Remove only regular files directly inside; unlink symlinks without
        # following them; skip subdirectories.
        try:
            children = list(entry.iterdir())
        except OSError:
            continue
        safe = True
        for child in children:
            try:
                cst = os.lstat(child)
            except OSError:
                safe = False
                break
            if stat.S_ISLNK(cst.st_mode):
                try:
                    child.unlink()
                except OSError:
                    safe = False
                    break
            elif stat.S_ISREG(cst.st_mode):
                try:
                    child.unlink()
                except OSError:
                    safe = False
                    break
            else:
                safe = False
                break
        if not safe:
            continue
        try:
            entry.rmdir()
        except OSError:
            continue
        removed += 1

    return removed


__all__ = [
    "CLIPBOARD_TIMEOUT_SECONDS",
    "IMAGE_MIME_PREFERENCE",
    "MAX_CLIPBOARD_BYTES",
    "TEMP_DIR_PREFIX",
    "TEMP_OWNER_FILE",
    "ClipboardContent",
    "ClipboardRunResult",
    "ClipboardTempStore",
    "cleanup_stale_temp_dirs",
    "extension_for_image",
    "is_f3_image_file",
    "is_previewable_image_file",
    "parse_pasted_file_paths",
    "parse_uri_list",
    "read_clipboard",
    "run_clipboard_command",
    "select_clipboard_backend",
]
