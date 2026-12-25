"""Ultra-lightweight modern dark Win32 GDI video & GIF player for Windows.

Renders raw 24-bit BGR frames decoded by ``ffmpeg`` straight to a sleek,
frameless dark-themed Win32 window via ``StretchDIBits`` (``user32.dll`` +
``gdi32.dll`` + optional Windows 11 ``dwmapi.dll`` rounded corners) with zero
GPU/Direct3D11/GUI-framework overhead.

Controls inside the window:
- Drag top header bar to move; drag edges/corners to resize
- Click ``✕`` or press ``Esc`` / ``q``: close immediately and reap children
- Click video, Play/Pause button, or press ``Space``: pause / resume / replay
- Click ``-5s`` / ``+5s`` buttons, press ``←`` / ``→``, or scroll wheel: seek
- Click or drag the bottom seek bar (with live hover time preview): jump to time
- Click ``Âm lượng`` / drag slider / press ``↑`` / ``↓`` / ``+`` / ``-`` / ``m``: volume & mute (when video has audio)
- Click ``Ghim``: toggle always-on-top
"""

from __future__ import annotations

import atexit
import ctypes
import ctypes.wintypes as wt
import os
import queue
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

from .inline_video import AudioClock, _terminate_process
from .media import VideoMetadata, format_duration

GDI_TARGET_FPS = 30
GDI_MAX_WIDTH = 1280
GDI_MAX_HEIGHT = 720
GDI_SEEK_STEP = 5.0
GDI_VOLUME_STEP = 5

# Layout metrics (pixels)
_HEADER_H = 38
_CONTROLS_H_VIDEO = 58
_CONTROLS_H_GIF = 32
_RESIZE_BORDER = 6
_SEEK_PAD_X = 16
_SEEK_ROW_Y = 10
_SEEK_HIT_TOP = 0
_SEEK_HIT_BOTTOM = 24
_BTN_ROW_Y = 28
_BTN_H = 24

# Win32 constants
_WS_POPUP = 0x80000000
_WS_THICKFRAME = 0x00040000
_WS_MINIMIZEBOX = 0x00020000
_WS_MAXIMIZEBOX = 0x00010000
_WS_CLIPCHILDREN = 0x02000000
_WS_VISIBLE = 0x10000000
_WS_STYLE = _WS_POPUP | _WS_THICKFRAME | _WS_MINIMIZEBOX | _WS_MAXIMIZEBOX | _WS_CLIPCHILDREN
_WS_EX_TOPMOST = 0x00000008
_WS_EX_APPWINDOW = 0x00040000
_CS_HREDRAW = 0x0002
_CS_VREDRAW = 0x0001
_SW_SHOWNORMAL = 1
_IDC_ARROW = 32512
_IDC_HAND = 32649
_WM_DESTROY = 0x0002
_WM_SIZE = 0x0005
_WM_PAINT = 0x000F
_WM_CLOSE = 0x0010
_WM_ERASEBKGND = 0x0014
_WM_SETCURSOR = 0x0020
_WM_GETMINMAXINFO = 0x0024
_WM_NCCALCSIZE = 0x0083
_WM_NCHITTEST = 0x0084
_WM_KEYDOWN = 0x0100
_WM_TIMER = 0x0113
_WM_MOUSEMOVE = 0x0200
_WM_LBUTTONDOWN = 0x0201
_WM_LBUTTONUP = 0x0202
_WM_MOUSEWHEEL = 0x020A
_WM_MOUSELEAVE = 0x02A3
_MK_LBUTTON = 0x0001
_HTCLIENT = 1
_HTCAPTION = 2
_HTLEFT = 10
_HTRIGHT = 11
_HTTOP = 12
_HTTOPLEFT = 13
_HTTOPRIGHT = 14
_HTBOTTOM = 15
_HTBOTTOMLEFT = 16
_HTBOTTOMRIGHT = 17
_VK_ESCAPE = 0x1B
_VK_SPACE = 0x20
_VK_LEFT = 0x25
_VK_UP = 0x26
_VK_RIGHT = 0x27
_VK_DOWN = 0x28
_VK_M = 0x4D
_VK_Q = 0x51
_VK_ADD = 0x6B
_VK_SUBTRACT = 0x6D
_VK_OEM_PLUS = 0xBB
_VK_OEM_MINUS = 0xBD
_SM_CXSCREEN = 0
_SM_CYSCREEN = 1
_DIB_RGB_COLORS = 0
_SRCCOPY = 0x00CC0020
_HALFTONE = 4
_BI_RGB = 0
_TRANSPARENT = 1
_DT_LEFT = 0x0000
_DT_CENTER = 0x0001
_DT_RIGHT = 0x0002
_DT_VCENTER = 0x0004
_DT_SINGLELINE = 0x0020
_DT_END_ELLIPSIS = 0x8000
_PS_SOLID = 0
_PS_NULL = 5
_FW_NORMAL = 400
_FW_SEMIBOLD = 600
_FW_BOLD = 700
_CLEARTYPE_QUALITY = 5
_TME_LEAVE = 0x00000002
_HWND_TOPMOST = -1
_HWND_NOTOPMOST = -2
_SWP_NOMOVE = 0x0002
_SWP_NOSIZE = 0x0001
_SWP_NOACTIVATE = 0x0010
_TIMER_ID = 1

# DWM attributes (Windows 11+)
_DWMWA_WINDOW_CORNER_PREFERENCE = 33
_DWMWCP_ROUND = 2
_DWMWA_BORDER_COLOR = 34

# Theme colors in Win32 COLORREF (0x00BBGGRR) matching m-tui dark teal palette
def _rgb(r: int, g: int, b: int) -> int:
    return (b << 16) | (g << 8) | r

_COL_CANVAS = _rgb(6, 15, 18)        # #060f12 deep matte video backdrop
_COL_CHROME = _rgb(11, 31, 36)       # #0b1f24 header / control bar
_COL_CHROME_ALT = _rgb(15, 42, 48)   # #0f2a30 subtle button bg
_COL_BTN_HOVER = _rgb(24, 65, 72)    # #184148 button hover
_COL_BTN_ACTIVE = _rgb(31, 86, 94)   # #1f565e active toggle bg
_COL_DIVIDER = _rgb(28, 69, 75)      # #1c454b crisp 1px separator
_COL_BORDER = _rgb(40, 84, 90)       # #28545a outer border
_COL_TRACK = _rgb(24, 58, 64)        # #183a40 seek bar track
_COL_TRACK_HOVER = _rgb(34, 78, 86)  # #224e56 hovered track
_COL_ACCENT = _rgb(94, 234, 212)     # #5eead4 m-tui teal accent
_COL_ACCENT_SOFT = _rgb(45, 212, 191)# #2dd4bf
_COL_TEXT = _rgb(230, 244, 243)      # #e6f4f3 primary text
_COL_MUTED = _rgb(134, 174, 178)     # #86aeb2 secondary text
_COL_DIM = _rgb(84, 124, 130)        # #547c82 disabled/hint text
_COL_CLOSE_HOVER = _rgb(220, 38, 38) # #dc2626 close button hover
_COL_BADGE_BG = _rgb(17, 49, 56)     # #113138 pill badge
_COL_WHITE = _rgb(248, 252, 252)

_ACTIVE_PLAYERS: set[WinGDIPlayer] = set()
_ACTIVE_LOCK = threading.Lock()
_CLASS_REGISTERED = False
_CLASS_LOCK = threading.Lock()
_CLASS_NAME = "MTuiGDIVideoWindowV2"


def _stop_all_gdi_players() -> None:
    with _ACTIVE_LOCK:
        players = list(_ACTIVE_PLAYERS)
    for player in players:
        try:
            player.stop()
        except Exception:
            pass


atexit.register(_stop_all_gdi_players)


def build_gdi_ffmpeg_args(
    path: Path,
    width: int,
    height: int,
    *,
    fps: int = GDI_TARGET_FPS,
    loop: bool = False,
    start_position: float = 0.0,
    realtime: bool = True,
) -> list[str]:
    """Build an ffmpeg rawvideo BGR24 command for zero-copy GDI StretchDIBits."""
    # Round width to a multiple of 4 so each BGR24 scanline is 4-byte aligned.
    width = max(4, (int(width) + 3) & ~3)
    height = max(2, int(height) & ~1)
    fps = max(1, int(fps))
    args = [
        "ffmpeg",
        "-nostdin",
        "-protocol_whitelist",
        "file,pipe",
        "-v",
        "error",
        "-threads",
        "2",
    ]
    if loop:
        args.extend(["-stream_loop", "-1"])
    if start_position > 0:
        args.extend(["-ss", f"{max(0.0, start_position):.3f}"])
    if realtime:
        args.append("-re")
    args.extend(
        [
            "-i",
            str(path),
            "-map",
            "0:v:0",
            "-an",
            "-sn",
            "-dn",
            "-vf",
            f"scale={width}:{height}:flags=bilinear,setsar=1",
            "-r",
            str(fps),
            "-fps_mode",
            "cfr",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "bgr24",
            "pipe:1",
        ]
    )
    return args


def compute_gdi_dimensions(
    metadata: VideoMetadata,
    screen_w: int,
    screen_h: int,
) -> tuple[int, int]:
    """Fit video into ~65% of the screen, capped at 1280x720, width % 4 == 0."""
    src_w = metadata.width if metadata.width > 0 else 640
    src_h = metadata.height if metadata.height > 0 else 360
    if metadata.rotation % 180 == 90:
        src_w, src_h = src_h, src_w
    max_w = min(GDI_MAX_WIDTH, max(360, int(screen_w * 0.65)))
    max_h = min(GDI_MAX_HEIGHT, max(240, int(screen_h * 0.65)))
    # Do not upscale tiny GIFs/videos more than 2x.
    scale = min(max_w / src_w, max_h / src_h, 2.0)
    w = max(240, int(round(src_w * scale)))
    h = max(160, int(round(src_h * scale)))
    # Align width to 4 bytes for zero-copy BGR24 DIB scanlines.
    w = max(4, (w + 3) & ~3)
    h = max(2, h & ~1)
    return w, h


class _BGRFrameReader:
    """Bounded background ffmpeg reader outputting raw 4-byte-aligned BGR24."""

    def __init__(
        self,
        args: list[str],
        width: int,
        height: int,
        fps: int,
        start_position: float,
        frames: queue.Queue[tuple[float, bytes]],
    ) -> None:
        self.args = args
        self.width = width
        self.height = height
        self.fps = max(1, fps)
        self.start_position = max(0.0, start_position)
        self.frames = frames
        self.frame_bytes = width * height * 3
        self.process: subprocess.Popen[bytes] | None = None
        self.thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._paused = threading.Event()
        self.ended = False

    def start(self) -> None:
        if self.thread is not None:
            return
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.process = subprocess.Popen(  # noqa: S603 - argument list, never a shell
            self.args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            shell=False,
            creationflags=creationflags,
        )
        self.thread = threading.Thread(
            target=self._run, name="m-tui-gdi-ffmpeg", daemon=True
        )
        self.thread.start()

    def set_paused(self, paused: bool) -> None:
        if paused:
            self._paused.set()
        else:
            self._paused.clear()

    def _run(self) -> None:
        proc = self.process
        stdout = proc.stdout if proc is not None else None
        if stdout is None:
            self.ended = True
            return
        index = 0
        expected = self.frame_bytes
        try:
            while not self._stop.is_set():
                while self._paused.is_set() and not self._stop.is_set():
                    time.sleep(0.02)
                if self._stop.is_set():
                    break
                buf = bytearray(expected)
                view = memoryview(buf)
                got = 0
                while got < expected and not self._stop.is_set():
                    chunk = stdout.read(expected - got)
                    if not chunk:
                        break
                    view[got : got + len(chunk)] = chunk
                    got += len(chunk)
                if got < expected:
                    break
                pos = self.start_position + (index / self.fps)
                index += 1
                item = (pos, bytes(buf))
                while not self._stop.is_set():
                    try:
                        self.frames.put(item, timeout=0.05)
                        break
                    except queue.Full:
                        continue
        except OSError:
            pass
        finally:
            self.ended = True
            try:
                stdout.close()
            except OSError:
                pass

    def stop(self) -> None:
        self._stop.set()
        self._paused.clear()
        proc = self.process
        if proc is not None:
            _terminate_process(proc)
        thread = self.thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.5)


if os.name == "nt":
    _LRESULT = ctypes.c_ssize_t
    _WPARAM = ctypes.c_size_t
    _LPARAM = ctypes.c_ssize_t
    _WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, wt.HWND, wt.UINT, _WPARAM, _LPARAM)

    class _WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wt.UINT),
            ("style", wt.UINT),
            ("lpfnWndProc", _WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wt.HINSTANCE),
            ("hIcon", wt.HICON),
            ("hCursor", wt.HANDLE),
            ("hbrBackground", wt.HBRUSH),
            ("lpszMenuName", wt.LPCWSTR),
            ("lpszClassName", wt.LPCWSTR),
            ("hIconSm", wt.HICON),
        ]

    class _PAINTSTRUCT(ctypes.Structure):
        _fields_ = [
            ("hdc", wt.HDC),
            ("fErase", wt.BOOL),
            ("rcPaint", wt.RECT),
            ("fRestore", wt.BOOL),
            ("fIncUpdate", wt.BOOL),
            ("rgbReserved", ctypes.c_byte * 32),
        ]

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wt.DWORD),
            ("biWidth", wt.LONG),
            ("biHeight", wt.LONG),
            ("biPlanes", wt.WORD),
            ("biBitCount", wt.WORD),
            ("biCompression", wt.DWORD),
            ("biSizeImage", wt.DWORD),
            ("biXPelsPerMeter", wt.LONG),
            ("biYPelsPerMeter", wt.LONG),
            ("biClrUsed", wt.DWORD),
            ("biClrImportant", wt.DWORD),
        ]

    class _BITMAPINFO(ctypes.Structure):
        _fields_ = [
            ("bmiHeader", _BITMAPINFOHEADER),
            ("bmiColors", wt.DWORD * 3),
        ]

    class _TRACKMOUSEEVENT(ctypes.Structure):
        _fields_ = [
            ("cbSize", wt.DWORD),
            ("dwFlags", wt.DWORD),
            ("hwndTrack", wt.HWND),
            ("dwHoverTime", wt.DWORD),
        ]

    class _MINMAXINFO(ctypes.Structure):
        _fields_ = [
            ("ptReserved", wt.POINT),
            ("ptMaxSize", wt.POINT),
            ("ptMaxPosition", wt.POINT),
            ("ptMinTrackSize", wt.POINT),
            ("ptMaxTrackSize", wt.POINT),
        ]

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    try:
        _dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        _dwmapi.DwmSetWindowAttribute.argtypes = [
            wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD
        ]
        _dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
    except Exception:
        _dwmapi = None

    _user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, _WPARAM, _LPARAM]
    _user32.DefWindowProcW.restype = _LRESULT
    _user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
    _user32.RegisterClassExW.restype = wt.ATOM
    _user32.CreateWindowExW.argtypes = [
        wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID,
    ]
    _user32.CreateWindowExW.restype = wt.HWND
    _user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    _user32.UpdateWindow.argtypes = [wt.HWND]
    _user32.DestroyWindow.argtypes = [wt.HWND]
    _user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, _WPARAM, _LPARAM]
    _user32.PostQuitMessage.argtypes = [ctypes.c_int]
    _user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
    _user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
    _user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
    _user32.SetTimer.argtypes = [wt.HWND, ctypes.c_size_t, wt.UINT, wt.LPVOID]
    _user32.KillTimer.argtypes = [wt.HWND, ctypes.c_size_t]
    _user32.BeginPaint.argtypes = [wt.HWND, ctypes.POINTER(_PAINTSTRUCT)]
    _user32.BeginPaint.restype = wt.HDC
    _user32.EndPaint.argtypes = [wt.HWND, ctypes.POINTER(_PAINTSTRUCT)]
    _user32.GetDC.argtypes = [wt.HWND]
    _user32.GetDC.restype = wt.HDC
    _user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
    _user32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    _user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    _user32.ScreenToClient.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
    _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _user32.SetWindowTextW.argtypes = [wt.HWND, wt.LPCWSTR]
    _user32.LoadCursorW.argtypes = [wt.HINSTANCE, wt.LPCWSTR]
    _user32.LoadCursorW.restype = wt.HANDLE
    _user32.SetCursor.argtypes = [wt.HANDLE]
    _user32.SetCursor.restype = wt.HANDLE
    _user32.FillRect.argtypes = [wt.HDC, ctypes.POINTER(wt.RECT), wt.HBRUSH]
    _user32.DrawTextW.argtypes = [
        wt.HDC, wt.LPCWSTR, ctypes.c_int, ctypes.POINTER(wt.RECT), wt.UINT
    ]
    _user32.SetForegroundWindow.argtypes = [wt.HWND]
    _user32.SetWindowPos.argtypes = [
        wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT
    ]
    _user32.TrackMouseEvent.argtypes = [ctypes.POINTER(_TRACKMOUSEEVENT)]
    _user32.SetCapture.argtypes = [wt.HWND]
    _user32.ReleaseCapture.argtypes = []
    _user32.InvalidateRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT), wt.BOOL]

    _gdi32.SetStretchBltMode.argtypes = [wt.HDC, ctypes.c_int]
    _gdi32.StretchDIBits.argtypes = [
        wt.HDC,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.POINTER(_BITMAPINFO), wt.UINT, wt.DWORD,
    ]
    _gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
    _gdi32.CreateCompatibleDC.restype = wt.HDC
    _gdi32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
    _gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP
    _gdi32.BitBlt.argtypes = [
        wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wt.HDC, ctypes.c_int, ctypes.c_int, wt.DWORD,
    ]
    _gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
    _gdi32.SelectObject.restype = wt.HGDIOBJ
    _gdi32.DeleteDC.argtypes = [wt.HDC]
    _gdi32.CreateSolidBrush.argtypes = [wt.DWORD]
    _gdi32.CreateSolidBrush.restype = wt.HBRUSH
    _gdi32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wt.DWORD]
    _gdi32.CreatePen.restype = wt.HPEN
    _gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
    _gdi32.RoundRect.argtypes = [
        wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int,
    ]
    _gdi32.Ellipse.argtypes = [
        wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int
    ]
    _gdi32.Polygon.argtypes = [wt.HDC, ctypes.POINTER(wt.POINT), ctypes.c_int]
    _gdi32.MoveToEx.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    _gdi32.LineTo.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
    _gdi32.SetBkMode.argtypes = [wt.HDC, ctypes.c_int]
    _gdi32.SetTextColor.argtypes = [wt.HDC, wt.DWORD]
    _gdi32.CreateFontW.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, wt.DWORD, wt.DWORD, wt.DWORD,
        wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.LPCWSTR,
    ]
    _gdi32.CreateFontW.restype = wt.HFONT

    _kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
    _kernel32.GetModuleHandleW.restype = wt.HMODULE

    _HWND_TO_PLAYER: dict[int, WinGDIPlayer] = {}

    def _global_wndproc(hwnd, msg, wparam, lparam):
        player = _HWND_TO_PLAYER.get(hwnd)
        if player is not None:
            try:
                return player._wndproc(hwnd, msg, wparam, lparam)
            except Exception:
                pass
        return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    _WNDPROC_CB = _WNDPROC(_global_wndproc)


def _in_rect(rect: tuple[int, int, int, int] | None, x: int, y: int) -> bool:
    if rect is None:
        return False
    return rect[0] <= x < rect[2] and rect[1] <= y < rect[3]


class WinGDIPlayer:
    """Frameless dark-themed Win32 GDI video/GIF window (~65 MB RAM total)."""

    def __init__(
        self,
        path: Path,
        metadata: VideoMetadata,
        *,
        loop: bool = False,
        start_position: float = 0.0,
        title_prefix: str = "m-tui",
        audio_output: str | None = None,
        audio_available: bool | None = None,
        on_close: Callable[[], None] | None = None,
    ) -> None:
        self.path = path
        self.metadata = metadata
        self.loop = bool(loop)
        self.start_position = max(0.0, float(start_position))
        self.title_prefix = title_prefix
        self.audio_output = audio_output
        self.audio_available = (
            shutil.which("mpv") is not None
            if audio_available is None
            else audio_available
        )
        self.on_close = on_close

        self._hwnd: int = 0
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._frames: queue.Queue[tuple[float, bytes]] = queue.Queue(maxsize=3)
        self._reader: _BGRFrameReader | None = None
        self._audio: AudioClock | None = None
        self._current_frame: bytes | None = None
        self._current_pos: float = self.start_position
        self._paused = False
        self._ended = False
        self._muted = False
        self._volume = 100
        self._last_nonzero_volume = 100
        self._pinned = True
        self._seek_preview = False
        self._dragging_seek = False
        self._dragging_volume = False
        self._pause_pos = self.start_position
        self._clock_started = time.monotonic()
        self._last_ui_paint = 0.0
        self._video_w = 640
        self._video_h = 360
        self._bmi = None
        self._hover_x = -1
        self._hover_y = -1
        self._hover_id = ""
        self._tracking_mouse = False
        self._closed_notified = False
        self._ready = threading.Event()
        self._brushes: dict[str, int] = {}
        self._pens: dict[str, int] = {}
        self._fonts: dict[str, int] = {}
        self._cursor_arrow = 0
        self._cursor_hand = 0

    @property
    def duration(self) -> float:
        return max(0.0, float(self.metadata.duration))

    @property
    def has_controls(self) -> bool:
        return not self.loop

    @property
    def controls_height(self) -> int:
        return _CONTROLS_H_VIDEO if self.has_controls else _CONTROLS_H_GIF

    @property
    def is_running(self) -> bool:
        return (
            not self._stop_event.is_set()
            and self._thread is not None
            and self._thread.is_alive()
        )

    def start(self) -> None:
        if os.name != "nt":
            raise RuntimeError("WinGDIPlayer is only available on Windows")
        if self._thread is not None:
            return
        with _ACTIVE_LOCK:
            _ACTIVE_PLAYERS.add(self)
        self._thread = threading.Thread(
            target=self._run_window, name="m-tui-gdi-player", daemon=True
        )
        self._thread.start()
        self._ready.wait(timeout=3.0)

    def stop(self) -> None:
        self._stop_event.set()
        hwnd = self._hwnd
        if hwnd and os.name == "nt":
            try:
                _user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
            except OSError:
                pass
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.5)
        self._cleanup_media()
        with _ACTIVE_LOCK:
            _ACTIVE_PLAYERS.discard(self)

    def _position(self) -> float:
        if self._paused:
            return self._pause_pos
        if self._ended and self.duration > 0:
            return self.duration
        audio = self._audio
        if audio is not None and not audio.error and audio.ready:
            return audio.position()
        return self.start_position + max(0.0, time.monotonic() - self._clock_started)

    def _start_media(self, position: float, *, realtime: bool = True) -> None:
        self._cleanup_media()
        self.start_position = max(0.0, position)
        self._pause_pos = self.start_position
        self._clock_started = time.monotonic()
        self._ended = False
        while True:
            try:
                self._frames.get_nowait()
            except queue.Empty:
                break
        args = build_gdi_ffmpeg_args(
            self.path,
            self._video_w,
            self._video_h,
            fps=GDI_TARGET_FPS,
            loop=self.loop,
            start_position=self.start_position,
            realtime=realtime,
        )
        self._reader = _BGRFrameReader(
            args,
            self._video_w,
            self._video_h,
            GDI_TARGET_FPS,
            self.start_position,
            self._frames,
        )
        needs_audio = (
            not self.loop
            and self.metadata.has_audio
            and self.audio_available
        )
        if needs_audio:
            self._audio = AudioClock(
                self.path,
                start_position=self.start_position,
                audio_output=self.audio_output,
                parent_death_signal=False,
                duration=self.duration,
                volume=self._volume,
            )
            self._audio.start()
            if self._muted or self._volume == 0:
                self._audio.set_muted(True)
        self._reader.start()
        if self._paused:
            self._seek_preview = True
            if self._audio is not None:
                self._audio.set_paused(True)

    def _cleanup_media(self) -> None:
        reader = self._reader
        self._reader = None
        if reader is not None:
            reader.stop()
        audio = self._audio
        self._audio = None
        if audio is not None:
            audio.stop()

    def _toggle_pause(self) -> None:
        if self.loop:
            return
        if self._ended:
            self._paused = False
            self._start_media(0.0, realtime=True)
            self._repaint_all()
            return
        if self._paused:
            self.start_position = self._pause_pos
            self._clock_started = time.monotonic()
            self._paused = False
            if self._audio is not None:
                self._audio.set_paused(False)
            if self._reader is not None:
                self._reader.set_paused(False)
        else:
            self._pause_pos = self._position()
            self._paused = True
            if self._audio is not None:
                self._audio.set_paused(True)
            if self._reader is not None:
                self._reader.set_paused(True)
        self._repaint_all()

    def _toggle_mute(self) -> None:
        if not (self.metadata.has_audio and self.audio_available):
            return
        if self._muted or self._volume == 0:
            self._muted = False
            if self._volume == 0:
                self._volume = max(10, self._last_nonzero_volume)
            if self._audio is not None:
                self._audio.set_volume(self._volume)
                self._audio.set_muted(False)
        else:
            self._last_nonzero_volume = self._volume
            self._muted = True
            if self._audio is not None:
                self._audio.set_muted(True)
        self._repaint_chrome()

    def _set_volume(self, volume: int) -> None:
        if not (self.metadata.has_audio and self.audio_available):
            return
        clamped = max(0, min(100, int(volume)))
        self._volume = clamped
        if clamped > 0:
            self._last_nonzero_volume = clamped
            if self._muted:
                self._muted = False
                if self._audio is not None:
                    self._audio.set_muted(False)
        else:
            self._muted = True
            if self._audio is not None:
                self._audio.set_muted(True)
        if self._audio is not None:
            self._audio.set_volume(clamped)
        self._repaint_chrome()

    def _volume_at_x(self, cw: int, ch: int, x: int) -> int:
        vr = self._layout(cw, ch).get("volume")
        if vr is None:
            return self._volume
        x0 = vr[0] + 6
        x1 = max(x0 + 1, vr[2] - 6)
        ratio = max(0.0, min(1.0, (x - x0) / (x1 - x0)))
        return int(round(ratio * 100))

    def _toggle_pin(self) -> None:
        hwnd = self._hwnd
        if not hwnd:
            return
        self._pinned = not self._pinned
        insert_after = _HWND_TOPMOST if self._pinned else _HWND_NOTOPMOST
        _user32.SetWindowPos(
            hwnd, insert_after, 0, 0, 0, 0,
            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE,
        )
        self._repaint_chrome()

    def _seek_to(self, target: float) -> None:
        if self.loop or self.duration <= 0:
            return
        clamped = max(0.0, min(target, max(0.0, self.duration - 0.1)))
        self._start_media(clamped, realtime=False)
        self._current_pos = clamped
        self._repaint_chrome()

    def _seek_ratio_at_x(self, cw: int, x: int) -> float:
        x0 = _SEEK_PAD_X
        x1 = max(x0 + 1, cw - _SEEK_PAD_X)
        return max(0.0, min(1.0, (x - x0) / (x1 - x0)))

    def _layout(self, cw: int, ch: int) -> dict[str, tuple[int, int, int, int]]:
        """Compute interactive hit rects in client coordinates."""
        rects: dict[str, tuple[int, int, int, int]] = {}
        # Header buttons (top-right)
        close_w = 40
        rects["close"] = (max(0, cw - close_w), 1, cw - 1, _HEADER_H - 1)
        pin_w = 54
        pin_x = max(0, cw - close_w - pin_w - 6)
        rects["pin"] = (pin_x, 7, pin_x + pin_w, _HEADER_H - 7)
        rects["header"] = (1, 1, cw - 1, _HEADER_H)

        ctrl_y = max(_HEADER_H, ch - self.controls_height)
        rects["canvas"] = (1, _HEADER_H, cw - 1, ctrl_y)
        rects["controls"] = (1, ctrl_y, cw - 1, ch - 1)

        if self.has_controls:
            if self.duration > 0:
                rects["seek"] = (
                    _SEEK_PAD_X - 4,
                    ctrl_y + _SEEK_HIT_TOP,
                    max(_SEEK_PAD_X + 4, cw - _SEEK_PAD_X + 4),
                    ctrl_y + _SEEK_HIT_BOTTOM,
                )
            by = ctrl_y + _BTN_ROW_Y
            x = _SEEK_PAD_X
            rects["play"] = (x, by, x + 36, by + _BTN_H)
            x += 42
            if self.duration > 0:
                rects["back"] = (x, by, x + 38, by + _BTN_H)
                x += 44
                rects["fwd"] = (x, by, x + 38, by + _BTN_H)
                x += 46
            if self.metadata.has_audio and self.audio_available:
                pct_w = 34
                vol_w = 74
                spk_w = 28
                pct_r = cw - _SEEK_PAD_X
                pct_l = pct_r - pct_w
                vol_r = pct_l - 4
                vol_l = vol_r - vol_w
                spk_r = vol_l - 4
                spk_l = spk_r - spk_w
                rects["mute"] = (spk_l, by, spk_r, by + _BTN_H)
                rects["volume"] = (vol_l, by, vol_r, by + _BTN_H)
                rects["vol_pct"] = (pct_l, by, pct_r, by + _BTN_H)
                rects["time"] = (x, by, max(x + 70, spk_l - 10), by + _BTN_H)
            else:
                rects["time"] = (x, by, max(x + 90, cw - _SEEK_PAD_X), by + _BTN_H)
        return rects

    def _hit_control(self, cw: int, ch: int, x: int, y: int) -> str:
        rects = self._layout(cw, ch)
        for key in ("close", "pin", "seek", "play", "back", "fwd", "mute", "volume"):
            if _in_rect(rects.get(key), x, y):
                return key
        return ""

    # -- GDI resource management ----------------------------------------

    def _init_gdi_resources(self) -> None:
        self._brushes = {
            "canvas": _gdi32.CreateSolidBrush(_COL_CANVAS),
            "chrome": _gdi32.CreateSolidBrush(_COL_CHROME),
            "btn": _gdi32.CreateSolidBrush(_COL_CHROME_ALT),
            "btn_hover": _gdi32.CreateSolidBrush(_COL_BTN_HOVER),
            "btn_active": _gdi32.CreateSolidBrush(_COL_BTN_ACTIVE),
            "divider": _gdi32.CreateSolidBrush(_COL_DIVIDER),
            "border": _gdi32.CreateSolidBrush(_COL_BORDER),
            "track": _gdi32.CreateSolidBrush(_COL_TRACK),
            "track_hover": _gdi32.CreateSolidBrush(_COL_TRACK_HOVER),
            "accent": _gdi32.CreateSolidBrush(_COL_ACCENT),
            "text": _gdi32.CreateSolidBrush(_COL_TEXT),
            "close_hover": _gdi32.CreateSolidBrush(_COL_CLOSE_HOVER),
            "badge": _gdi32.CreateSolidBrush(_COL_BADGE_BG),
            "white": _gdi32.CreateSolidBrush(_COL_WHITE),
        }
        self._pens = {
            "null": _gdi32.CreatePen(_PS_NULL, 0, 0),
            "border": _gdi32.CreatePen(_PS_SOLID, 1, _COL_BORDER),
            "divider": _gdi32.CreatePen(_PS_SOLID, 1, _COL_DIVIDER),
            "accent": _gdi32.CreatePen(_PS_SOLID, 2, _COL_ACCENT),
            "accent_thin": _gdi32.CreatePen(_PS_SOLID, 1, _COL_ACCENT),
            "text": _gdi32.CreatePen(_PS_SOLID, 2, _COL_TEXT),
            "muted": _gdi32.CreatePen(_PS_SOLID, 1, _COL_MUTED),
            "close": _gdi32.CreatePen(_PS_SOLID, 2, _COL_CLOSE_HOVER),
            "canvas": _gdi32.CreatePen(_PS_SOLID, 2, _COL_CANVAS),
        }
        self._fonts = {
            "title": _gdi32.CreateFontW(
                -14, 0, 0, 0, _FW_SEMIBOLD, 0, 0, 0, 1, 0, 0, _CLEARTYPE_QUALITY, 0, "Segoe UI"
            ),
            "ui": _gdi32.CreateFontW(
                -12, 0, 0, 0, _FW_SEMIBOLD, 0, 0, 0, 1, 0, 0, _CLEARTYPE_QUALITY, 0, "Segoe UI"
            ),
            "small": _gdi32.CreateFontW(
                -11, 0, 0, 0, _FW_NORMAL, 0, 0, 0, 1, 0, 0, _CLEARTYPE_QUALITY, 0, "Segoe UI"
            ),
            "mono": _gdi32.CreateFontW(
                -12, 0, 0, 0, _FW_NORMAL, 0, 0, 0, 1, 0, 0, _CLEARTYPE_QUALITY, 0, "Cascadia Mono"
            ),
        }
        self._cursor_arrow = _user32.LoadCursorW(None, ctypes.cast(_IDC_ARROW, wt.LPCWSTR))
        self._cursor_hand = _user32.LoadCursorW(None, ctypes.cast(_IDC_HAND, wt.LPCWSTR))

    def _free_gdi_resources(self) -> None:
        for pool in (self._brushes, self._pens, self._fonts):
            for obj in pool.values():
                if obj:
                    _gdi32.DeleteObject(obj)
            pool.clear()

    # -- Drawing helpers (double-buffered for chrome) -------------------

    def _fill_round_rect(
        self, hdc: int, rect: tuple[int, int, int, int], radius: int, brush_key: str, pen_key: str = "null"
    ) -> None:
        _gdi32.SelectObject(hdc, self._brushes[brush_key])
        _gdi32.SelectObject(hdc, self._pens[pen_key])
        _gdi32.RoundRect(hdc, rect[0], rect[1], rect[2], rect[3], radius, radius)

    def _draw_text(
        self,
        hdc: int,
        text: str,
        rect: tuple[int, int, int, int],
        *,
        font_key: str = "ui",
        color: int = _COL_TEXT,
        align: int = _DT_CENTER,
    ) -> None:
        _gdi32.SelectObject(hdc, self._fonts[font_key])
        _gdi32.SetBkMode(hdc, _TRANSPARENT)
        _gdi32.SetTextColor(hdc, color)
        rc = wt.RECT(rect[0], rect[1], rect[2], rect[3])
        _user32.DrawTextW(hdc, text, -1, ctypes.byref(rc), align | _DT_VCENTER | _DT_SINGLELINE | _DT_END_ELLIPSIS)

    def _draw_play_icon(self, hdc: int, cx: int, cy: int, size: int, brush_key: str) -> None:
        pts = (wt.POINT * 3)(
            wt.POINT(cx - size // 2 + 1, cy - size // 2),
            wt.POINT(cx - size // 2 + 1, cy + size // 2),
            wt.POINT(cx + size // 2 + 2, cy),
        )
        _gdi32.SelectObject(hdc, self._brushes[brush_key])
        _gdi32.SelectObject(hdc, self._pens["null"])
        _gdi32.Polygon(hdc, pts, 3)

    def _draw_pause_icon(self, hdc: int, cx: int, cy: int, size: int, brush_key: str) -> None:
        bar_w = max(3, size // 3)
        gap = max(3, size // 3)
        half_h = size // 2
        left_x = cx - gap // 2 - bar_w
        right_x = cx + gap // 2 + 1
        _user32.FillRect(hdc, ctypes.byref(wt.RECT(left_x, cy - half_h, left_x + bar_w, cy + half_h)), self._brushes[brush_key])
        _user32.FillRect(hdc, ctypes.byref(wt.RECT(right_x, cy - half_h, right_x + bar_w, cy + half_h)), self._brushes[brush_key])

    def _draw_speaker_icon(self, hdc: int, cx: int, cy: int, volume: int, muted: bool) -> None:
        """Draw a crisp vector speaker cone with mute X or volume waves."""
        is_off = muted or volume <= 0
        cone_brush = "text" if not is_off else "divider"
        # Speaker box + flared cone
        pts = (wt.POINT * 6)(
            wt.POINT(cx - 7, cy - 2),
            wt.POINT(cx - 4, cy - 2),
            wt.POINT(cx, cy - 6),
            wt.POINT(cx, cy + 6),
            wt.POINT(cx - 4, cy + 2),
            wt.POINT(cx - 7, cy + 2),
        )
        _gdi32.SelectObject(hdc, self._brushes[cone_brush])
        _gdi32.SelectObject(hdc, self._pens["null"])
        _gdi32.Polygon(hdc, pts, 6)
        if is_off:
            _gdi32.SelectObject(hdc, self._pens["close"])
            _gdi32.MoveToEx(hdc, cx + 2, cy - 3, None)
            _gdi32.LineTo(hdc, cx + 8, cy + 3)
            _gdi32.MoveToEx(hdc, cx + 7, cy - 3, None)
            _gdi32.LineTo(hdc, cx + 1, cy + 3)
        else:
            _gdi32.SelectObject(hdc, self._pens["accent_thin"])
            # Inner wave (volume > 0)
            _gdi32.MoveToEx(hdc, cx + 3, cy - 3, None)
            _gdi32.LineTo(hdc, cx + 4, cy)
            _gdi32.LineTo(hdc, cx + 3, cy + 3)
            # Outer wave (volume > 50)
            if volume > 50:
                _gdi32.MoveToEx(hdc, cx + 6, cy - 5, None)
                _gdi32.LineTo(hdc, cx + 8, cy)
                _gdi32.LineTo(hdc, cx + 6, cy + 5)

    def _paint_header(self, hdc: int, cw: int, rects: dict[str, tuple[int, int, int, int]]) -> None:
        mem_dc = _gdi32.CreateCompatibleDC(hdc)
        bmp = _gdi32.CreateCompatibleBitmap(hdc, cw, _HEADER_H)
        old_bmp = _gdi32.SelectObject(mem_dc, bmp)
        try:
            _user32.FillRect(mem_dc, ctypes.byref(wt.RECT(0, 0, cw, _HEADER_H)), self._brushes["chrome"])
            # Top & side outer border accent
            _user32.FillRect(mem_dc, ctypes.byref(wt.RECT(0, _HEADER_H - 1, cw, _HEADER_H)), self._brushes["divider"])

            # Glowing teal status dot
            _gdi32.SelectObject(mem_dc, self._brushes["accent"])
            _gdi32.SelectObject(mem_dc, self._pens["null"])
            _gdi32.Ellipse(mem_dc, 14, 15, 22, 23)

            # Title + resolution/mode pill
            kind_label = "GIF" if self.loop else "Video"
            if self.title_prefix != "m-tui":
                title = self.title_prefix
            else:
                title = f"m-tui · {kind_label}"
            pin_rect = rects["pin"]
            title_right = max(40, pin_rect[0] - 10)
            self._draw_text(
                mem_dc,
                title,
                (28, 0, title_right, _HEADER_H - 1),
                font_key="title",
                color=_COL_TEXT,
                align=_DT_LEFT,
            )

            # Pin-on-top toggle pill
            pin_bg = "btn_active" if self._pinned else ("btn_hover" if self._hover_id == "pin" else "btn")
            pin_col = _COL_ACCENT if self._pinned else _COL_MUTED
            self._fill_round_rect(mem_dc, pin_rect, 8, pin_bg)
            self._draw_text(mem_dc, "Ghim", pin_rect, font_key="small", color=pin_col)

            # Close button (✕)
            cr = rects["close"]
            if self._hover_id == "close":
                _user32.FillRect(mem_dc, ctypes.byref(wt.RECT(cr[0], 0, cw, _HEADER_H - 1)), self._brushes["close_hover"])
            cx = (cr[0] + cr[2]) // 2
            cy = (cr[1] + cr[3]) // 2
            _gdi32.SelectObject(mem_dc, self._pens["text"])
            _gdi32.MoveToEx(mem_dc, cx - 5, cy - 5, None)
            _gdi32.LineTo(mem_dc, cx + 6, cy + 6)
            _gdi32.MoveToEx(mem_dc, cx + 5, cy - 5, None)
            _gdi32.LineTo(mem_dc, cx - 6, cy + 6)

            _gdi32.BitBlt(hdc, 0, 0, cw, _HEADER_H, mem_dc, 0, 0, _SRCCOPY)
        finally:
            _gdi32.SelectObject(mem_dc, old_bmp)
            _gdi32.DeleteObject(bmp)
            _gdi32.DeleteDC(mem_dc)

    def _paint_controls(self, hdc: int, cw: int, ch: int, rects: dict[str, tuple[int, int, int, int]]) -> None:
        ctrl_h = self.controls_height
        ctrl_y = max(_HEADER_H, ch - ctrl_h)
        mem_dc = _gdi32.CreateCompatibleDC(hdc)
        bmp = _gdi32.CreateCompatibleBitmap(hdc, cw, ctrl_h)
        old_bmp = _gdi32.SelectObject(mem_dc, bmp)
        try:
            _user32.FillRect(mem_dc, ctypes.byref(wt.RECT(0, 0, cw, ctrl_h)), self._brushes["chrome"])
            _user32.FillRect(mem_dc, ctypes.byref(wt.RECT(0, 0, cw, 1)), self._brushes["divider"])

            if not self.has_controls:
                # Minimal sleek GIF footer
                self._draw_text(
                    mem_dc,
                    f"GIF · Lặp tự động   ({self._video_w}×{self._video_h})",
                    (_SEEK_PAD_X, 1, cw - 110, ctrl_h),
                    font_key="small",
                    color=_COL_MUTED,
                    align=_DT_LEFT,
                )
                self._draw_text(
                    mem_dc,
                    "Esc / q: đóng",
                    (cw - 110, 1, cw - _SEEK_PAD_X, ctrl_h),
                    font_key="small",
                    color=_COL_DIM,
                    align=_DT_RIGHT,
                )
                _gdi32.BitBlt(hdc, 0, ctrl_y, cw, ctrl_h, mem_dc, 0, 0, _SRCCOPY)
                return

            # 1. Seek bar with rounded track, teal fill, scrubber knob & hover preview
            if self.duration > 0:
                x0 = _SEEK_PAD_X
                x1 = max(x0 + 10, cw - _SEEK_PAD_X)
                seek_hot = self._dragging_seek or self._hover_id == "seek"
                bar_h = 8 if seek_hot else 6
                bar_y = _SEEK_ROW_Y + (1 if not seek_hot else 0)
                self._fill_round_rect(
                    mem_dc,
                    (x0, bar_y, x1, bar_y + bar_h),
                    bar_h,
                    "track_hover" if seek_hot else "track",
                )
                ratio = max(0.0, min(1.0, self._position() / self.duration))
                fill_x = x0 + int(round((x1 - x0) * ratio))
                if fill_x > x0 + 2:
                    self._fill_round_rect(
                        mem_dc, (x0, bar_y, fill_x, bar_y + bar_h), bar_h, "accent"
                    )
                # Circular scrubber thumb
                r = 7 if seek_hot else 5
                cy = bar_y + bar_h // 2
                _gdi32.SelectObject(mem_dc, self._brushes["white"])
                _gdi32.SelectObject(mem_dc, self._pens["accent"] if seek_hot else self._pens["canvas"])
                _gdi32.Ellipse(mem_dc, fill_x - r, cy - r, fill_x + r, cy + r)

            # 2. Play / Pause button
            pr = rects["play"]
            local_pr = (pr[0], pr[1] - ctrl_y, pr[2], pr[3] - ctrl_y)
            self._fill_round_rect(
                mem_dc,
                local_pr,
                8,
                "btn_hover" if self._hover_id == "play" else "btn_active",
            )
            pcx = (local_pr[0] + local_pr[2]) // 2
            pcy = (local_pr[1] + local_pr[3]) // 2
            if self._paused or self._ended:
                self._draw_play_icon(mem_dc, pcx, pcy, 10, "accent")
            else:
                self._draw_pause_icon(mem_dc, pcx, pcy, 10, "accent")

            # 3. -5s and +5s buttons
            for key, label in (("back", "-5s"), ("fwd", "+5s")):
                br = rects.get(key)
                if br is not None:
                    local_br = (br[0], br[1] - ctrl_y, br[2], br[3] - ctrl_y)
                    self._fill_round_rect(
                        mem_dc,
                        local_br,
                        8,
                        "btn_hover" if self._hover_id == key else "btn",
                    )
                    self._draw_text(
                        mem_dc,
                        label,
                        local_br,
                        font_key="small",
                        color=_COL_TEXT if self._hover_id == key else _COL_MUTED,
                    )

            # 4. Time readout (shows hovered target time while scrubbing/hovering seek)
            tr = rects["time"]
            local_tr = (tr[0], tr[1] - ctrl_y, tr[2], tr[3] - ctrl_y)
            pos = min(self._position(), self.duration) if self.duration > 0 else self._position()
            if self.duration > 0:
                if (self._hover_id == "seek" or self._dragging_seek) and self._hover_x >= 0:
                    hover_t = self._seek_ratio_at_x(cw, self._hover_x) * self.duration
                    time_str = f"{format_duration(pos)} / {format_duration(self.duration)}  → {format_duration(hover_t)}"
                    t_col = _COL_ACCENT
                else:
                    time_str = f"{format_duration(pos)} / {format_duration(self.duration)}"
                    t_col = _COL_TEXT
            else:
                time_str = format_duration(pos)
                t_col = _COL_TEXT
            self._draw_text(mem_dc, time_str, local_tr, font_key="mono", color=t_col, align=_DT_LEFT)

            # 5. Speaker button + Volume slider + % readout (when audio exists)
            mr = rects.get("mute")
            vr = rects.get("volume")
            pr_pct = rects.get("vol_pct")
            hint_right = cw - _SEEK_PAD_X
            if mr is not None and vr is not None and pr_pct is not None:
                local_mr = (mr[0], mr[1] - ctrl_y, mr[2], mr[3] - ctrl_y)
                m_bg = "btn_hover" if self._hover_id == "mute" else ("btn_active" if self._muted else "btn")
                self._fill_round_rect(mem_dc, local_mr, 8, m_bg)
                self._draw_speaker_icon(
                    mem_dc,
                    (local_mr[0] + local_mr[2]) // 2,
                    (local_mr[1] + local_mr[3]) // 2,
                    self._volume,
                    self._muted,
                )

                local_vr = (vr[0], vr[1] - ctrl_y, vr[2], vr[3] - ctrl_y)
                vol_hot = self._dragging_volume or self._hover_id == "volume"
                vx0 = local_vr[0] + 6
                vx1 = max(vx0 + 6, local_vr[2] - 6)
                vcy = (local_vr[1] + local_vr[3]) // 2
                vbar_h = 6 if vol_hot else 4
                self._fill_round_rect(
                    mem_dc,
                    (vx0, vcy - vbar_h // 2, vx1, vcy + vbar_h // 2),
                    vbar_h,
                    "track_hover" if vol_hot else "track",
                )
                eff_vol = 0 if self._muted else self._volume
                vfill_x = vx0 + int(round((vx1 - vx0) * (eff_vol / 100.0)))
                if vfill_x > vx0 + 1:
                    self._fill_round_rect(
                        mem_dc,
                        (vx0, vcy - vbar_h // 2, vfill_x, vcy + vbar_h // 2),
                        vbar_h,
                        "accent",
                    )
                vr_knob = 6 if vol_hot else 4
                _gdi32.SelectObject(mem_dc, self._brushes["white"] if eff_vol > 0 else self._brushes["divider"])
                _gdi32.SelectObject(mem_dc, self._pens["accent"] if vol_hot else self._pens["canvas"])
                _gdi32.Ellipse(
                    mem_dc,
                    vfill_x - vr_knob,
                    vcy - vr_knob,
                    vfill_x + vr_knob,
                    vcy + vr_knob,
                )

                local_pct = (pr_pct[0], pr_pct[1] - ctrl_y, pr_pct[2], pr_pct[3] - ctrl_y)
                self._draw_text(
                    mem_dc,
                    f"{eff_vol}%",
                    local_pct,
                    font_key="small",
                    color=_COL_MUTED if self._muted else _COL_TEXT,
                    align=_DT_RIGHT,
                )
                hint_right = mr[0] - 12
            if cw >= 640 and hint_right - local_tr[0] >= 300:
                hint_text = (
                    "Space: dừng · ←/→: tua · ↑/↓: loa"
                    if mr is not None
                    else "Space: dừng · ←/→: tua · Esc: đóng"
                )
                self._draw_text(
                    mem_dc,
                    hint_text,
                    (hint_right - 220, local_tr[1], hint_right, local_tr[3]),
                    font_key="small",
                    color=_COL_DIM,
                    align=_DT_RIGHT,
                )

            _gdi32.BitBlt(hdc, 0, ctrl_y, cw, ctrl_h, mem_dc, 0, 0, _SRCCOPY)
        finally:
            _gdi32.SelectObject(mem_dc, old_bmp)
            _gdi32.DeleteObject(bmp)
            _gdi32.DeleteDC(mem_dc)

    def _paint_canvas(self, hdc: int, cw: int, ch: int) -> None:
        ctrl_y = max(_HEADER_H, ch - self.controls_height)
        vid_x0 = 1
        vid_y0 = _HEADER_H
        vid_w = max(1, cw - 2)
        vid_h = max(1, ctrl_y - _HEADER_H)

        frame = self._current_frame
        if frame is not None and self._bmi is not None:
            scale = min(vid_w / self._video_w, vid_h / self._video_h)
            dw = max(1, int(round(self._video_w * scale)))
            dh = max(1, int(round(self._video_h * scale)))
            dx = vid_x0 + (vid_w - dw) // 2
            dy = vid_y0 + (vid_h - dh) // 2
            bg = self._brushes["canvas"]
            if dy > vid_y0:
                _user32.FillRect(hdc, ctypes.byref(wt.RECT(vid_x0, vid_y0, cw - 1, dy)), bg)
                _user32.FillRect(hdc, ctypes.byref(wt.RECT(vid_x0, dy + dh, cw - 1, ctrl_y)), bg)
            if dx > vid_x0:
                _user32.FillRect(hdc, ctypes.byref(wt.RECT(vid_x0, dy, dx, dy + dh)), bg)
                _user32.FillRect(hdc, ctypes.byref(wt.RECT(dx + dw, dy, cw - 1, dy + dh)), bg)
            _gdi32.SetStretchBltMode(hdc, _HALFTONE)
            _gdi32.StretchDIBits(
                hdc,
                dx, dy, dw, dh,
                0, 0, self._video_w, self._video_h,
                frame,
                ctypes.byref(self._bmi),
                _DIB_RGB_COLORS,
                _SRCCOPY,
            )
            # Crisp centered Play/Replay badge when paused or finished
            if not self.loop and (self._paused or self._ended):
                cx = vid_x0 + vid_w // 2
                cy = vid_y0 + vid_h // 2
                rad = 28
                _gdi32.SelectObject(hdc, self._brushes["chrome"])
                _gdi32.SelectObject(hdc, self._pens["accent"])
                _gdi32.Ellipse(hdc, cx - rad, cy - rad, cx + rad, cy + rad)
                self._draw_play_icon(hdc, cx + 1, cy, 20, "accent")
        else:
            _user32.FillRect(hdc, ctypes.byref(wt.RECT(vid_x0, vid_y0, cw - 1, ctrl_y)), self._brushes["canvas"])
            self._draw_text(
                hdc,
                "Đang tải khung hình...",
                (vid_x0, vid_y0, cw - 1, ctrl_y),
                font_key="ui",
                color=_COL_MUTED,
            )

    def _paint_border(self, hdc: int, cw: int, ch: int) -> None:
        b = self._brushes["border"]
        _user32.FillRect(hdc, ctypes.byref(wt.RECT(0, 0, cw, 1)), b)
        _user32.FillRect(hdc, ctypes.byref(wt.RECT(0, ch - 1, cw, ch)), b)
        _user32.FillRect(hdc, ctypes.byref(wt.RECT(0, 0, 1, ch)), b)
        _user32.FillRect(hdc, ctypes.byref(wt.RECT(cw - 1, 0, cw, ch)), b)

    def _paint_all(self, hwnd: int, hdc: int) -> None:
        rect = wt.RECT()
        _user32.GetClientRect(hwnd, ctypes.byref(rect))
        cw = max(1, rect.right - rect.left)
        ch = max(1, rect.bottom - rect.top)
        rects = self._layout(cw, ch)
        self._paint_header(hdc, cw, rects)
        self._paint_canvas(hdc, cw, ch)
        self._paint_controls(hdc, cw, ch, rects)
        self._paint_border(hdc, cw, ch)

    def _repaint_all(self) -> None:
        hwnd = self._hwnd
        if not hwnd:
            return
        hdc = _user32.GetDC(hwnd)
        if hdc:
            try:
                self._paint_all(hwnd, hdc)
            finally:
                _user32.ReleaseDC(hwnd, hdc)

    def _repaint_chrome(self) -> None:
        hwnd = self._hwnd
        if not hwnd:
            return
        rect = wt.RECT()
        _user32.GetClientRect(hwnd, ctypes.byref(rect))
        cw = max(1, rect.right - rect.left)
        ch = max(1, rect.bottom - rect.top)
        rects = self._layout(cw, ch)
        hdc = _user32.GetDC(hwnd)
        if hdc:
            try:
                self._paint_header(hdc, cw, rects)
                self._paint_controls(hdc, cw, ch, rects)
                self._paint_border(hdc, cw, ch)
            finally:
                _user32.ReleaseDC(hwnd, hdc)

    def _tick(self, hwnd: int) -> None:
        if self._stop_event.is_set():
            _user32.DestroyWindow(hwnd)
            return
        if self._paused and not self._seek_preview:
            return
        if self._ended:
            return
        if self._paused and self._seek_preview:
            try:
                pos, raw = self._frames.get_nowait()
            except queue.Empty:
                return
            self._seek_preview = False
            self._current_pos, self._current_frame = pos, raw
            if self._reader is not None:
                self._reader.set_paused(True)
            self._repaint_all()
            return
        target_pos = self._position()
        latest: tuple[float, bytes] | None = None
        while True:
            try:
                pos, raw = self._frames.get_nowait()
            except queue.Empty:
                break
            latest = (pos, raw)
            if pos >= target_pos - 0.02:
                break
        now = time.monotonic()
        if latest is not None:
            self._current_pos, self._current_frame = latest
            rect = wt.RECT()
            _user32.GetClientRect(hwnd, ctypes.byref(rect))
            cw = max(1, rect.right - rect.left)
            ch = max(1, rect.bottom - rect.top)
            hdc = _user32.GetDC(hwnd)
            if hdc:
                try:
                    self._paint_canvas(hdc, cw, ch)
                    if self.has_controls and now - self._last_ui_paint >= 0.12:
                        self._last_ui_paint = now
                        self._paint_controls(hdc, cw, ch, self._layout(cw, ch))
                        self._paint_border(hdc, cw, ch)
                finally:
                    _user32.ReleaseDC(hwnd, hdc)
        elif (
            not self.loop
            and self._reader is not None
            and self._reader.ended
            and self._frames.empty()
            and (self._audio is None or self._audio.ended or self._audio.error)
        ):
            self._ended = True
            self._repaint_all()

    def _wndproc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == _WM_NCCALCSIZE:
            # Remove standard white Win32 title bar while keeping thick resize frame.
            return 0
        if msg == _WM_GETMINMAXINFO:
            mmi = ctypes.cast(lparam, ctypes.POINTER(_MINMAXINFO)).contents
            mmi.ptMinTrackSize.x = 340
            mmi.ptMinTrackSize.y = 220
            return 0
        if msg == _WM_NCHITTEST:
            pt = wt.POINT(
                ctypes.c_short(lparam & 0xFFFF).value,
                ctypes.c_short((lparam >> 16) & 0xFFFF).value,
            )
            _user32.ScreenToClient(hwnd, ctypes.byref(pt))
            rect = wt.RECT()
            _user32.GetClientRect(hwnd, ctypes.byref(rect))
            cw = rect.right - rect.left
            ch = rect.bottom - rect.top
            b = _RESIZE_BORDER
            on_l = pt.x < b
            on_r = pt.x >= cw - b
            on_t = pt.y < b
            on_b = pt.y >= ch - b
            if on_t and on_l:
                return _HTTOPLEFT
            if on_t and on_r:
                return _HTTOPRIGHT
            if on_b and on_l:
                return _HTBOTTOMLEFT
            if on_b and on_r:
                return _HTBOTTOMRIGHT
            if on_l:
                return _HTLEFT
            if on_r:
                return _HTRIGHT
            if on_t:
                return _HTTOP
            if on_b:
                return _HTBOTTOM
            if pt.y < _HEADER_H:
                rects = self._layout(cw, ch)
                if _in_rect(rects["close"], pt.x, pt.y) or _in_rect(rects["pin"], pt.x, pt.y):
                    return _HTCLIENT
                return _HTCAPTION
            return _HTCLIENT
        if msg == _WM_ERASEBKGND:
            return 1
        if msg == _WM_SETCURSOR:
            if (lparam & 0xFFFF) == _HTCLIENT:
                _user32.SetCursor(self._cursor_hand if self._hover_id else self._cursor_arrow)
                return 1
            return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)
        if msg == _WM_PAINT:
            ps = _PAINTSTRUCT()
            hdc = _user32.BeginPaint(hwnd, ctypes.byref(ps))
            if hdc:
                try:
                    self._paint_all(hwnd, hdc)
                finally:
                    _user32.EndPaint(hwnd, ctypes.byref(ps))
            return 0
        if msg == _WM_TIMER:
            self._tick(hwnd)
            return 0
        if msg == _WM_KEYDOWN:
            if wparam in (_VK_ESCAPE, _VK_Q):
                _user32.DestroyWindow(hwnd)
                return 0
            if wparam == _VK_SPACE:
                self._toggle_pause()
                return 0
            if wparam == _VK_LEFT:
                self._seek_to(self._position() - GDI_SEEK_STEP)
                return 0
            if wparam == _VK_RIGHT:
                self._seek_to(self._position() + GDI_SEEK_STEP)
                return 0
            if wparam in (_VK_UP, _VK_OEM_PLUS, _VK_ADD):
                self._set_volume(self._volume + GDI_VOLUME_STEP)
                return 0
            if wparam in (_VK_DOWN, _VK_OEM_MINUS, _VK_SUBTRACT):
                self._set_volume(self._volume - GDI_VOLUME_STEP)
                return 0
            if wparam == _VK_M:
                self._toggle_mute()
                return 0
        if msg == _WM_MOUSEWHEEL:
            if not self.loop:
                delta = ctypes.c_short((wparam >> 16) & 0xFFFF).value
                pt = wt.POINT(
                    ctypes.c_short(lparam & 0xFFFF).value,
                    ctypes.c_short((lparam >> 16) & 0xFFFF).value,
                )
                _user32.ScreenToClient(hwnd, ctypes.byref(pt))
                rect = wt.RECT()
                _user32.GetClientRect(hwnd, ctypes.byref(rect))
                rects = self._layout(
                    max(1, rect.right - rect.left),
                    max(1, rect.bottom - rect.top),
                )
                if any(
                    _in_rect(rects.get(k), pt.x, pt.y)
                    for k in ("mute", "volume", "vol_pct")
                ):
                    step = GDI_VOLUME_STEP if delta > 0 else -GDI_VOLUME_STEP
                    self._set_volume(self._volume + step)
                elif self.duration > 0:
                    self._seek_to(self._position() + (2.0 if delta > 0 else -2.0))
            return 0
        if msg == _WM_MOUSEMOVE:
            x = ctypes.c_short(lparam & 0xFFFF).value
            y = ctypes.c_short((lparam >> 16) & 0xFFFF).value
            if not self._tracking_mouse:
                tme = _TRACKMOUSEEVENT(ctypes.sizeof(_TRACKMOUSEEVENT), _TME_LEAVE, hwnd, 0)
                _user32.TrackMouseEvent(ctypes.byref(tme))
                self._tracking_mouse = True
            rect = wt.RECT()
            _user32.GetClientRect(hwnd, ctypes.byref(rect))
            cw = max(1, rect.right - rect.left)
            ch = max(1, rect.bottom - rect.top)
            self._hover_x, self._hover_y = x, y
            if self._dragging_seek and (wparam & _MK_LBUTTON):
                self._seek_to(self._seek_ratio_at_x(cw, x) * self.duration)
                return 0
            if self._dragging_volume and (wparam & _MK_LBUTTON):
                self._set_volume(self._volume_at_x(cw, ch, x))
                return 0
            new_hover = self._hit_control(cw, ch, x, y)
            if new_hover != self._hover_id or new_hover == "seek":
                self._hover_id = new_hover
                self._repaint_chrome()
            return 0
        if msg == _WM_MOUSELEAVE:
            self._tracking_mouse = False
            self._hover_x = -1
            self._hover_y = -1
            if self._hover_id:
                self._hover_id = ""
                self._repaint_chrome()
            return 0
        if msg == _WM_LBUTTONDOWN:
            x = ctypes.c_short(lparam & 0xFFFF).value
            y = ctypes.c_short((lparam >> 16) & 0xFFFF).value
            rect = wt.RECT()
            _user32.GetClientRect(hwnd, ctypes.byref(rect))
            cw = max(1, rect.right - rect.left)
            ch = max(1, rect.bottom - rect.top)
            hit = self._hit_control(cw, ch, x, y)
            if hit == "close":
                _user32.DestroyWindow(hwnd)
            elif hit == "pin":
                self._toggle_pin()
            elif hit == "play":
                self._toggle_pause()
            elif hit == "back":
                self._seek_to(self._position() - GDI_SEEK_STEP)
            elif hit == "fwd":
                self._seek_to(self._position() + GDI_SEEK_STEP)
            elif hit == "mute":
                self._toggle_mute()
            elif hit == "volume":
                self._dragging_volume = True
                _user32.SetCapture(hwnd)
                self._set_volume(self._volume_at_x(cw, ch, x))
            elif hit == "seek":
                self._dragging_seek = True
                _user32.SetCapture(hwnd)
                self._seek_to(self._seek_ratio_at_x(cw, x) * self.duration)
            elif _in_rect(self._layout(cw, ch)["canvas"], x, y):
                self._toggle_pause()
            return 0
        if msg == _WM_LBUTTONUP:
            if self._dragging_seek or self._dragging_volume:
                self._dragging_seek = False
                self._dragging_volume = False
                _user32.ReleaseCapture()
                self._repaint_chrome()
            return 0
        if msg == _WM_CLOSE:
            _user32.DestroyWindow(hwnd)
            return 0
        if msg == _WM_DESTROY:
            _user32.KillTimer(hwnd, _TIMER_ID)
            _user32.PostQuitMessage(0)
            return 0
        return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _ensure_class_registered(self, hinst: int) -> None:
        global _CLASS_REGISTERED
        with _CLASS_LOCK:
            if _CLASS_REGISTERED:
                return
            wc = _WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
            wc.style = _CS_HREDRAW | _CS_VREDRAW
            wc.lpfnWndProc = _WNDPROC_CB
            wc.hInstance = hinst
            wc.hCursor = _user32.LoadCursorW(None, ctypes.cast(_IDC_ARROW, wt.LPCWSTR))
            wc.lpszClassName = _CLASS_NAME
            _user32.RegisterClassExW(ctypes.byref(wc))
            _CLASS_REGISTERED = True

    def _apply_dwm_style(self, hwnd: int) -> None:
        if _dwmapi is None:
            return
        try:
            pref = ctypes.c_int(_DWMWCP_ROUND)
            _dwmapi.DwmSetWindowAttribute(
                hwnd, _DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(pref), ctypes.sizeof(pref)
            )
            border = wt.DWORD(_COL_BORDER)
            _dwmapi.DwmSetWindowAttribute(
                hwnd, _DWMWA_BORDER_COLOR, ctypes.byref(border), ctypes.sizeof(border)
            )
        except Exception:
            pass

    def _run_window(self) -> None:
        hinst = _kernel32.GetModuleHandleW(None)
        self._ensure_class_registered(hinst)
        self._init_gdi_resources()
        screen_w = _user32.GetSystemMetrics(_SM_CXSCREEN) or 1920
        screen_h = _user32.GetSystemMetrics(_SM_CYSCREEN) or 1080
        self._video_w, self._video_h = compute_gdi_dimensions(
            self.metadata, screen_w, screen_h
        )
        win_w = max(380, self._video_w + 2)
        win_h = _HEADER_H + self._video_h + self.controls_height + 1
        win_x = max(0, (screen_w - win_w) // 2)
        win_y = max(0, (screen_h - win_h) // 2)

        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = self._video_w
        bmi.bmiHeader.biHeight = -self._video_h  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 24
        bmi.bmiHeader.biCompression = _BI_RGB
        self._bmi = bmi

        hwnd = _user32.CreateWindowExW(
            _WS_EX_TOPMOST | _WS_EX_APPWINDOW,
            _CLASS_NAME,
            self.title_prefix,
            _WS_STYLE | _WS_VISIBLE,
            win_x,
            win_y,
            win_w,
            win_h,
            None,
            None,
            hinst,
            None,
        )
        if not hwnd:
            self._free_gdi_resources()
            self._ready.set()
            self._notify_closed()
            return
        self._hwnd = hwnd
        _HWND_TO_PLAYER[hwnd] = self
        try:
            self._apply_dwm_style(hwnd)
            _user32.ShowWindow(hwnd, _SW_SHOWNORMAL)
            _user32.UpdateWindow(hwnd)
            _user32.SetForegroundWindow(hwnd)
            self._start_media(self.start_position, realtime=True)
            _user32.SetTimer(hwnd, _TIMER_ID, 16, None)  # ~60 Hz blit timer
            self._ready.set()

            msg = wt.MSG()
            while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            self._stop_event.set()
            _HWND_TO_PLAYER.pop(hwnd, None)
            self._hwnd = 0
            self._cleanup_media()
            self._current_frame = None
            self._free_gdi_resources()
            with _ACTIVE_LOCK:
                _ACTIVE_PLAYERS.discard(self)
            self._notify_closed()

    def _notify_closed(self) -> None:
        if self._closed_notified:
            return
        self._closed_notified = True
        cb = self.on_close
        if cb is not None:
            try:
                cb()
            except Exception:
                pass
