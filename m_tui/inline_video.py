"""Inline video playback for the Textual messenger.

The decoder and the audio clock live in small daemon threads.  They only put
immutable frames/positions into bounded queues; all widget and terminal work
is performed by the Textual UI thread.  Kitty images use two alternating
ids and raw, zlib-compressed RGB frames rather than a PNG per frame.
"""

from __future__ import annotations

import base64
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
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from PIL import Image as PILImage
from rich.color import Color
from rich.console import Console, ConsoleOptions, RenderResult
from rich.control import Control
from rich.measure import Measurement
from rich.segment import Segment
from rich.style import Style
from textual.geometry import Size
from textual.widget import Widget

from .media import MediaError, VideoMetadata, format_duration

INLINE_FPS = 15
FALLBACK_FPS = 8
FRAME_QUEUE_SIZE = 2
LATE_FRAME_SECONDS = 0.150
FRAME_AHEAD_SECONDS = 0.075
HINT_INTERVAL_SECONDS = 0.5


@dataclass(frozen=True)
class VideoFrame:
    """One tightly packed RGB frame and its absolute stream position."""

    position: float
    width: int
    height: int
    rgb: bytes

    @property
    def nbytes(self) -> int:
        return len(self.rgb)


@dataclass
class PlaybackStats:
    """Counters shared by the reader thread and the UI thread."""

    decoded_frames: int = 0
    dropped_frames: int = 0
    bytes_read: int = 0
    source_ended: bool = False
    error: str = ""

    def snapshot(self) -> dict[str, int | bool | str]:
        return {
            "decoded_frames": self.decoded_frames,
            "dropped_frames": self.dropped_frames,
            "bytes_read": self.bytes_read,
            "source_ended": self.source_ended,
            "error": self.error,
        }


def _absolute_media_path(path: Path) -> str:
    """Return an absolute path, rejecting relative untrusted input."""
    if not path.is_absolute():
        raise MediaError("inline video requires an absolute cache path")
    return str(path)


def build_ffmpeg_args(
    path: Path,
    width: int,
    height: int,
    *,
    fps: int = INLINE_FPS,
    loop: bool = False,
    start_position: float = 0.0,
) -> list[str]:
    """Build the safe rawvideo decoder command.

    ffmpeg's normal autorotation is intentionally left enabled: it applies
    the display matrix before the scale filter, so rotated phone videos keep
    their displayed aspect ratio.  The probe swaps the source dimensions for
    90/270 degree rotations when calculating the destination box.
    """
    width = max(1, int(width))
    height = max(1, int(height))
    fps = max(1, int(fps))
    source = _absolute_media_path(path)
    args = [
        "ffmpeg",
        "-nostdin",
        "-protocol_whitelist",
        "file,pipe",
        "-v",
        "error",
    ]
    if loop:
        args.extend(["-stream_loop", "-1"])
    if start_position > 0:
        args.extend(["-ss", f"{max(0.0, start_position):.3f}"])
    # Do not decode an entire long video into the bounded queue before the
    # audio clock reaches it.  The UI can still drop frames when it falls behind.
    args.append("-re")
    args.extend(
        [
            "-i",
            source,
            "-map",
            "0:v:0",
            "-an",
            "-sn",
            "-dn",
            "-vf",
            f"scale={width}:{height}:flags=lanczos,setsar=1",
            "-r",
            str(fps),
            "-fps_mode",
            "cfr",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ]
    )
    return args


def build_audio_mpv_args(
    path: Path,
    socket_path: Path,
    *,
    start_position: float = 0.0,
    loop: bool = False,
    audio_output: str | None = None,
) -> list[str]:
    """Build an audio-only mpv command with a private IPC socket."""
    source = _absolute_media_path(path)
    if not socket_path.is_absolute():
        raise MediaError("mpv IPC socket requires an absolute path")
    args = [
        "mpv",
        "--no-video",
        "--no-config",
        "--load-scripts=no",
        "--ytdl=no",
        "--no-terminal",
        "--autoload-files=no",
        "--input-default-bindings=no",
        "--really-quiet",
        f"--input-ipc-server={socket_path}",
    ]
    if audio_output:
        # Tests pass ``null``; normal interactive use leaves this unset so
        # the user's selected audio output is used.
        args.append(f"--ao={audio_output}")
    if loop:
        args.append("--loop-file=inf")
    if start_position > 0:
        args.append(f"--start={max(0.0, start_position):.3f}")
    args.extend(["--", source])
    return args


# This wrapper is exec'd before ffmpeg/mpv.  Unlike preexec_fn, it does not
# run Python callbacks in a forked, potentially threaded parent.  The parent
# pid check closes the small race where the parent dies before prctl runs.
_PDEATHSIG_WRAPPER = (
    "import ctypes,os,signal,sys;"
    "parent=int(sys.argv[1]);"
    "sys.exit(0) if os.getppid()!=parent else None;"
    "ctypes.CDLL(None,use_errno=True).prctl(1,signal.SIGKILL,0,0,0);"
    "os.execvpe(sys.argv[2],sys.argv[2:],os.environ)"
)


def spawn_child(
    args: list[str],
    *,
    stdin: int | None = subprocess.DEVNULL,
    stdout: int | None = subprocess.DEVNULL,
    stderr: int | None = subprocess.DEVNULL,
    parent_death_signal: bool = True,
) -> subprocess.Popen[bytes]:
    """Spawn a child which is killed if the app is killed on Linux."""
    command = list(args)
    if parent_death_signal and sys.platform.startswith("linux"):
        command = [
            sys.executable,
            "-c",
            _PDEATHSIG_WRAPPER,
            str(os.getpid()),
            *command,
        ]
    return subprocess.Popen(  # noqa: S603 - argument list, never a shell
        command,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        shell=False,
        start_new_session=os.name != "nt",
    )


def _terminate_process(process: subprocess.Popen[bytes] | None) -> None:
    """Reap one child, escalating only if it does not exit promptly."""
    if process is None:
        return
    try:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=1.0)
        except (subprocess.TimeoutExpired, OSError):
            pass
    except (OSError, ChildProcessError):
        pass


def _read_exact(stream, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


class FFmpegReader:
    """Read raw frames off the UI thread into a two-frame queue."""

    def __init__(
        self,
        args: list[str],
        *,
        width: int,
        height: int,
        fps: int,
        start_position: float,
        frames: queue.Queue[VideoFrame],
        stats: PlaybackStats,
        parent_death_signal: bool = True,
        position_clock: Callable[[], float] | None = None,
    ) -> None:
        self.args = args
        self.width = width
        self.height = height
        self.fps = fps
        self.start_position = start_position
        self.frames = frames
        self.stats = stats
        self.parent_death_signal = parent_death_signal
        self.position_clock = position_clock
        self.process: subprocess.Popen[bytes] | None = None
        self.thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._resume = threading.Event()
        self._resume.set()
        self._lock = threading.Lock()
        self._paused = False
        self._pause_started = 0.0
        self._paused_total = 0.0

    def start(self) -> None:
        self.process = spawn_child(
            self.args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            parent_death_signal=self.parent_death_signal,
        )
        self.thread = threading.Thread(
            target=self._run,
            name="m-tui-ffmpeg-reader",
            daemon=True,
        )
        self.thread.start()

    def _put_latest(self, frame: VideoFrame) -> None:
        """Never let a slow UI grow the queue or stop the decoder."""
        while True:
            try:
                self.frames.put_nowait(frame)
                return
            except queue.Full:
                try:
                    self.frames.get_nowait()
                    with self._lock:
                        self.stats.dropped_frames += 1
                except queue.Empty:
                    pass

    def set_paused(self, paused: bool) -> None:
        """Stop consuming frames while the presentation clock is paused."""
        with self._lock:
            if paused == self._paused:
                return
            now = time.monotonic()
            if paused:
                self._paused = True
                self._pause_started = now
                self._resume.clear()
            else:
                self._paused_total += max(0.0, now - self._pause_started)
                self._paused = False
                self._resume.set()

    def _wait_until_due(self, started: float, index: int) -> bool:
        """Pace frames, excluding time spent paused, without blocking stop."""
        while not self._stop.is_set():
            now = time.monotonic()
            with self._lock:
                paused = self._paused
                paused_total = self._paused_total
                pause_started = self._pause_started
            if paused:
                paused_total += max(0.0, now - pause_started)
            target = started + index / self.fps + paused_total
            delay = target - now
            if delay <= 0 and not paused:
                return True
            wait = 0.05 if paused else min(0.05, max(0.001, delay))
            self._stop.wait(wait)
        return False

    def _run(self) -> None:
        process = self.process
        if process is None or process.stdout is None:
            return
        frame_size = self.width * self.height * 3
        index = 0
        started: float | None = None
        origin = self.start_position
        try:
            while not self._stop.is_set():
                if not self._resume.wait(0.05):
                    continue
                data = _read_exact(process.stdout, frame_size)
                if not data:
                    break
                if len(data) != frame_size:
                    break
                if started is None:
                    started = time.monotonic()
                    if self.position_clock is not None:
                        # Codec and IPC startup take real time.  Anchor the
                        # first decoded frame to the presentation clock so a
                        # startup delay cannot make every later frame late.
                        origin = max(self.start_position, self.position_clock())
                # ffmpeg can emit bursts even with -re.  Backpressure those
                # bursts at the target rate instead of letting the bounded
                # queue discard every intermediate frame.
                if not self._wait_until_due(started, index):
                    break
                frame = VideoFrame(
                    position=origin + index / self.fps,
                    width=self.width,
                    height=self.height,
                    rgb=data,
                )
                index += 1
                with self._lock:
                    self.stats.decoded_frames += 1
                    self.stats.bytes_read += len(data)
                self._put_latest(frame)
        except (OSError, ValueError) as exc:
            if not self._stop.is_set():
                with self._lock:
                    self.stats.error = str(exc)
        finally:
            with self._lock:
                self.stats.source_ended = True
            try:
                process.stdout.close()
            except OSError:
                pass
            try:
                returncode = process.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                returncode = None
            if (
                returncode not in (0, None)
                and not self._stop.is_set()
            ):
                with self._lock:
                    self.stats.error = f"ffmpeg exited with code {returncode}"

    def stop(self) -> None:
        self._stop.set()
        self._resume.set()
        process = self.process
        _terminate_process(process)
        if process is not None and process.stdout is not None:
            try:
                process.stdout.close()
            except OSError:
                pass
        thread = self.thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        while True:
            try:
                self.frames.get_nowait()
            except queue.Empty:
                break


class AudioClock:
    """An audio-only mpv child and its newline-delimited IPC clock."""

    def __init__(
        self,
        path: Path,
        *,
        start_position: float = 0.0,
        loop: bool = False,
        audio_output: str | None = None,
        parent_death_signal: bool = True,
    ) -> None:
        self.path = path
        self.start_position = start_position
        self.loop = loop
        self.audio_output = audio_output
        self.parent_death_signal = parent_death_signal
        self.process: subprocess.Popen[bytes] | None = None
        self.thread: threading.Thread | None = None
        self.directory: Path | None = None
        self.socket_path: Path | None = None
        self._commands: queue.Queue[tuple[str, object]] = queue.Queue()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._position = float(start_position)
        self._updated = time.monotonic()
        self._paused = False
        self._ended = False
        self._error = ""
        self._request_id = 0
        self._ready = threading.Event()

    def start(self) -> None:
        if os.name == "nt":
            import secrets

            self.socket_path = Path(r"\\.\pipe\m-tui-" + secrets.token_hex(16))
        else:
            self.directory = Path(tempfile.mkdtemp(prefix="m-tui-inline-audio-"))
            os.chmod(self.directory, 0o700)
            self.socket_path = self.directory / "mpv.sock"
        args = build_audio_mpv_args(
            self.path,
            self.socket_path,
            start_position=self.start_position,
            loop=self.loop,
            audio_output=self.audio_output,
        )
        self.process = spawn_child(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            parent_death_signal=self.parent_death_signal,
        )
        self.thread = threading.Thread(
            target=self._run,
            name="m-tui-audio-clock",
            daemon=True,
        )
        self.thread.start()

    @property
    def ready(self) -> bool:
        return self._ready.is_set()

    @property
    def ended(self) -> bool:
        with self._lock:
            return self._ended

    @property
    def error(self) -> str:
        with self._lock:
            return self._error

    def position(self) -> float:
        with self._lock:
            position = self._position
            updated = self._updated
            paused = self._paused
            ended = self._ended
        if not paused and not ended:
            position += max(0.0, time.monotonic() - updated)
        return max(0.0, position)

    def set_paused(self, paused: bool) -> None:
        current = self.position()
        with self._lock:
            if paused == self._paused:
                return
            if paused:
                self._position = current
            self._paused = paused
            self._updated = time.monotonic()
        self._commands.put(("pause", paused))

    def seek(self, delta: float) -> float:
        """Seek relative seconds (clamped at 0); returns the new position.

        The local clock moves immediately so the UI never shows a stale
        position; the mpv child applies the absolute seek before its next
        position poll (commands are drained before polling in ``_run``).
        """
        current = self.position()
        target = max(0.0, current + delta)
        with self._lock:
            self._position = target
            self._updated = time.monotonic()
        self._commands.put(("seek", target))
        return target

    def _set_position(self, value: object) -> None:
        try:
            position = float(value)
        except (TypeError, ValueError):
            return
        now = time.monotonic()
        with self._lock:
            if self._paused:
                # A delayed mpv reply must not overwrite a local pause/seek.
                self._ready.set()
                return
            first_report = not self._ready.is_set()
            if not first_report and not self._ended:
                estimated = self._position + max(0.0, now - self._updated)
                # IPC polling can report a slightly older position than the
                # interpolated clock.  Never move the presentation clock back.
                position = max(position, estimated)
            self._position = position
            self._updated = now
            self._ready.set()

    def _next_request_id(self) -> int:
        with self._lock:
            self._request_id += 1
            return self._request_id

    @staticmethod
    def _send_request(stream, request_id: int, command: list[object]) -> dict:
        message = {"command": command, "request_id": request_id}
        stream.write(json.dumps(message, separators=(",", ":")).encode() + b"\n")
        stream.flush()
        while True:
            line = stream.readline()
            if not line:
                raise EOFError("mpv IPC closed")
            try:
                response = json.loads(line)
            except json.JSONDecodeError:
                continue
            if response.get("request_id") == request_id:
                return response

    def _run(self) -> None:
        process = self.process
        socket_path = self.socket_path
        if process is None or socket_path is None:
            return
        sock: socket.socket | None = None
        stream = None
        try:
            deadline = time.monotonic() + 5.0
            while not self._stop.is_set() and time.monotonic() < deadline:
                if process.poll() is not None:
                    raise EOFError("mpv exited before IPC was ready")
                if os.name == "nt":
                    try:
                        stream = open(socket_path, "r+b", buffering=0)
                        break
                    except OSError:
                        pass
                elif socket_path.exists():
                    try:
                        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        sock.settimeout(0.25)
                        sock.connect(str(socket_path))
                        break
                    except OSError:
                        try:
                            sock.close()
                        except OSError:
                            pass
                        sock = None
                time.sleep(0.02)
            if sock is not None:
                stream = sock.makefile("rwb")
            if stream is None:
                raise EOFError("mpv IPC did not become ready")
            next_poll = 0.0
            while not self._stop.is_set():
                if process.poll() is not None:
                    with self._lock:
                        self._ended = True
                    break
                while True:
                    try:
                        command, value = self._commands.get_nowait()
                    except queue.Empty:
                        break
                    request_id = self._next_request_id()
                    if command == "pause":
                        self._send_request(
                            stream,
                            request_id,
                            ["set_property", "pause", bool(value)],
                        )
                    elif command == "seek":
                        self._send_request(
                            stream,
                            request_id,
                            ["seek", float(value), "absolute"],
                        )
                    elif command == "quit":
                        self._send_request(stream, request_id, ["quit"])
                        return
                now = time.monotonic()
                if now >= next_poll:
                    request_id = self._next_request_id()
                    try:
                        response = self._send_request(
                            stream, request_id, ["get_property", "time-pos"]
                        )
                        if response.get("error") == "success":
                            self._set_position(response.get("data"))
                    except (OSError, EOFError, socket.timeout):
                        # A transient IPC timeout must not stop audio.  The
                        # monotonic interpolation below keeps the clock moving.
                        pass
                    next_poll = time.monotonic() + 0.1
                else:
                    time.sleep(0.01)
        except (OSError, EOFError, socket.timeout) as exc:
            if not self._stop.is_set():
                with self._lock:
                    self._error = str(exc)
                    self._ended = True
        finally:
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass
            try:
                if sock is not None:
                    sock.close()
            except OSError:
                pass

    def stop(self) -> None:
        self._stop.set()
        self._commands.put(("quit", True))
        _terminate_process(self.process)
        thread = self.thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        if self.socket_path is not None and os.name != "nt":
            try:
                self.socket_path.unlink(missing_ok=True)
            except OSError:
                pass
        if self.directory is not None:
            try:
                self.directory.rmdir()
            except OSError:
                pass


def _tgp_message(payload: str = "", **kwargs: object) -> str:
    from textual_image._terminal import prepare_terminal_sequence

    fields = ",".join(
        f"{key}={value}" for key, value in kwargs.items() if value is not None
    )
    sequence = f"\x1b_G{fields};{payload}\x1b\\"
    return prepare_terminal_sequence(sequence)


def _transmit_rgb_frame(
    frame: VideoFrame,
    image_id: int,
    cell_width: int,
    cell_height: int,
) -> str:
    """Transmit raw RGB with zlib and create a virtual placement."""
    compressed = base64.b64encode(zlib.compress(frame.rgb, level=1)).decode("ascii")
    chunks = [compressed[i : i + 4096] for i in range(0, len(compressed), 4096)] or [""]
    messages: list[str] = []
    for index, chunk in enumerate(chunks):
        messages.append(
            _tgp_message(
                chunk,
                a="t",
                t="d",
                i=image_id,
                f=24,
                s=frame.width,
                v=frame.height,
                o="z",
                m=1 if index + 1 < len(chunks) else 0,
                q=2,
            )
        )
    messages.append(
        _tgp_message(
            a="p",
            i=image_id,
            c=cell_width,
            r=cell_height,
            U=1,
            q=2,
        )
    )
    return "".join(messages)


def _delete_tgp_image(image_id: int) -> str:
    # d=I deletes placements for this image id, not every visible placement.
    return _tgp_message(a="d", d="I", i=image_id, q=2)


class _PlayerRenderable:
    def __init__(self, widget: InlineVideoWidget) -> None:
        self.widget = widget

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        if self.widget.kitty:
            yield from self.widget._kitty_segments()
        else:
            yield from self.widget._halfcell_segments()

    def __rich_measure__(self, console: Console, options: ConsoleOptions) -> Measurement:
        return Measurement(self.widget.cell_width, self.widget.cell_width)


class InlineVideoWidget(Widget):
    """A fixed-cell-box video surface with double-buffered kitty ids."""

    can_focus = False

    def __init__(
        self,
        app,
        *,
        cell_size: Size,
        pixel_size: tuple[int, int],
        kitty: bool,
    ) -> None:
        super().__init__(classes="message-media inline-video")
        self._player_app = app
        self.cell_width = max(1, int(cell_size.width))
        self.cell_height = max(1, int(cell_size.height))
        self.pixel_width = max(1, int(pixel_size[0]))
        self.pixel_height = max(1, int(pixel_size[1]))
        self.kitty = kitty
        self.styles.width = self.cell_width
        self.styles.height = self.cell_height
        self._ids = [self._new_image_id(), self._new_image_id()]
        while self._ids[1] == self._ids[0]:
            self._ids[1] = self._new_image_id()
        self._current = 0
        self._allocated: set[int] = set()
        self._retired: set[int] = set()
        self._pending: VideoFrame | None = None
        self._frame: VideoFrame | None = None
        self._cleaned = False
        self.frames_displayed = 0
        self.dropped_frames = 0
        self.bytes_written = 0
        self.frame_bytes_written = 0
        self.write_error = ""
        self._halfcell_cache: tuple[VideoFrame, list[Segment]] | None = None

    @staticmethod
    def _new_image_id() -> int:
        # The high byte is represented by a diacritic and the low three
        # bytes by the placeholder colour, just as in textual-image.
        import random

        return random.randrange(1, 2**32)

    @property
    def frame(self) -> VideoFrame | None:
        return self._frame

    @property
    def frame_position(self) -> float | None:
        return self._frame.position if self._frame is not None else None

    @property
    def allocated_image_ids(self) -> frozenset[int]:
        return frozenset(self._allocated)

    def render(self) -> _PlayerRenderable:
        return _PlayerRenderable(self)

    def get_content_width(self, container: Size, viewport: Size) -> int:
        return self.cell_width

    def get_content_height(self, container: Size, viewport: Size, width: int) -> int:
        return self.cell_height

    def cancel_pending(self) -> None:
        """Drop a queued repaint without changing the currently shown frame."""
        if self._pending is not None:
            self.dropped_frames += 1
            self._pending = None

    def submit_frame(self, frame: VideoFrame) -> None:
        """Draw a frame now when possible, otherwise queue one repaint."""
        if self._cleaned:
            self.dropped_frames += 1
            return
        region = self._direct_region() if self.kitty else None
        if region is not None:
            self._draw_direct_kitty(frame, region)
            return
        if self._pending is not None:
            self.dropped_frames += 1
        self._pending = frame
        self.refresh()

    def _direct_region(self):
        """Return the visible part of the widget for atomic direct drawing."""
        if not self.is_mounted:
            return None
        try:
            region = self.region
            viewport = self._player_app.query_one("#conversation").scrollable_content_region
            if (
                region.width == self.cell_width
                and region.height == self.cell_height
                and region.right > viewport.x
                and region.x < viewport.right
                and region.bottom > viewport.y
                and region.y < viewport.bottom
            ):
                return region
        except Exception:
            pass
        return None

    def _placeholder_line(
        self, image_id: int, row: int, first_column: int = 0, end_column: int | None = None
    ) -> str:
        from textual_image.renderable.tgp import _NUMBER_TO_DIACRITIC, _PLACEHOLDER

        id_char = chr(_NUMBER_TO_DIACRITIC[(image_id >> 24) & 255])
        return "".join(
            f"{chr(_PLACEHOLDER)}{chr(_NUMBER_TO_DIACRITIC[row])}"
            f"{chr(_NUMBER_TO_DIACRITIC[column])}{id_char}"
            for column in range(first_column, self.cell_width if end_column is None else end_column)
        )

    def _direct_placeholder_sequence(self, image_id: int, region) -> str:
        color = f"\x1b[38;2;{(image_id >> 16) & 255};{(image_id >> 8) & 255};{image_id & 255}m"
        viewport = self._player_app.query_one("#conversation").scrollable_content_region
        first_column = max(0, viewport.x - region.x)
        end_column = min(self.cell_width, viewport.right - region.x)
        first_row = max(0, viewport.y - region.y)
        end_row = min(self.cell_height, viewport.bottom - region.y)
        parts: list[str] = []
        for row in range(first_row, end_row):
            parts.append(Control.move_to(region.x + first_column, region.y + row).segment.text)
            parts.append(color)
            parts.append(self._placeholder_line(image_id, row, first_column, end_column))
        # Restore only the foreground; the message's background is preserved.
        parts.append("\x1b[39m")
        return "".join(parts)

    def _draw_direct_kitty(self, frame: VideoFrame, region) -> None:
        """Transmit, switch placeholders, then delete in one writer item."""
        if self._pending is not None:
            self.dropped_frames += 1
            self._pending = None
        if self._frame is None and not self._allocated:
            target = self._current
            previous = None
        else:
            target = 1 - self._current
            previous = self._ids[self._current]
        target_id = self._ids[target]
        if target_id in self._retired:
            self.dropped_frames += 1
            return
        transmission = _transmit_rgb_frame(
            frame, target_id, self.cell_width, self.cell_height
        )
        sequence = transmission + self._direct_placeholder_sequence(target_id, region)
        if previous is not None and previous in self._allocated:
            sequence += _delete_tgp_image(previous)
        self._write(sequence)
        self.frame_bytes_written += len(transmission.encode("utf-8"))
        self._allocated.add(target_id)
        if previous is not None:
            self._allocated.discard(previous)
        self._current = target
        self._frame = frame
        self.frames_displayed += 1

    def _write(self, sequence: str) -> None:
        if self._cleaned or not sequence:
            return
        try:
            driver = getattr(self._player_app, "_driver", None)
            if driver is not None:
                # LinuxDriver serializes complete strings through its writer
                # thread.  This method is only called on the UI thread.
                driver.write(sequence)
                driver.flush()
            self.bytes_written += len(sequence.encode("utf-8"))
        except Exception as exc:  # terminal shutdown must not kill the app
            self.write_error = str(exc)

    def _retire_image(self, image_id: int) -> None:
        if self._cleaned:
            return
        self._retired.discard(image_id)
        if image_id not in self._allocated:
            return
        self._write(_delete_tgp_image(image_id))
        self._allocated.discard(image_id)

    def _schedule_retire(self, image_id: int) -> None:
        self._retired.add(image_id)
        scheduled = False
        try:
            scheduled = self._player_app.call_after_refresh(self._retire_image, image_id)
        except Exception:
            scheduled = False
        if not scheduled:
            self._retire_image(image_id)

    def _kitty_segments(self) -> Iterable[Segment]:
        if self._pending is not None and not self._cleaned:
            frame = self._pending
            self._pending = None
            if self._frame is None and not self._allocated:
                target = self._current
                previous = None
            else:
                target = 1 - self._current
                previous = self._ids[self._current]
            target_id = self._ids[target]
            if target_id in self._retired:
                # The previous delete callback has not run yet.  Drop rather
                # than reuse an id while its delete is still in flight.
                self.dropped_frames += 1
            else:
                sequence = _transmit_rgb_frame(
                    frame, target_id, self.cell_width, self.cell_height
                )
                self._write(sequence)
                self.frame_bytes_written += len(sequence.encode("utf-8"))
                self._allocated.add(target_id)
                self._current = target
                self._frame = frame
                self.frames_displayed += 1
                if previous is not None and previous != target_id:
                    self._schedule_retire(previous)

        image_id = self._ids[self._current]
        style = Style(
            color=(
                f"rgb({(image_id >> 16) & 255}, "
                f"{(image_id >> 8) & 255}, {image_id & 255})"
            )
        )
        for row in range(self.cell_height):
            yield Segment(self._placeholder_line(image_id, row) + "\n", style=style)

    def _halfcell_segments(self) -> Iterable[Segment]:
        if self._pending is not None:
            self._frame = self._pending
            self._pending = None
            self.frames_displayed += 1
            self._halfcell_cache = None
        frame = self._frame
        if frame is None:
            for _ in range(self.cell_height):
                yield Segment(" " * self.cell_width + "\n")
            return
        if self._halfcell_cache is None or self._halfcell_cache[0] is not frame:
            image = PILImage.frombytes("RGB", (frame.width, frame.height), frame.rgb)
            image = image.resize(
                (self.cell_width, self.cell_height * 2),
                PILImage.Resampling.BILINEAR,
            )
            pixels = image.load()
            segments: list[Segment] = []
            for row in range(self.cell_height):
                for column in range(self.cell_width):
                    upper = pixels[column, row * 2]
                    lower = pixels[column, row * 2 + 1]
                    segments.append(
                        Segment(
                            "▀",
                            style=Style(
                                color=Color.from_rgb(*upper[:3]),
                                bgcolor=Color.from_rgb(*lower[:3]),
                            ),
                        )
                    )
                segments.append(Segment("\n"))
            self._halfcell_cache = (frame, segments)
        yield from self._halfcell_cache[1]

    def cleanup(self) -> None:
        """Delete every transmitted id; safe to call more than once."""
        if self._cleaned:
            return
        self._pending = None
        for image_id in list(self._allocated):
            self._write(_delete_tgp_image(image_id))
        self._cleaned = True
        self._allocated.clear()
        self._retired.clear()
        self._halfcell_cache = None

    def on_unmount(self) -> None:
        self.cleanup()


class InlineVideoController:
    """Own one inline playback and all of its processes and timers."""

    def __init__(
        self,
        app,
        message_widget,
        *,
        thread_id: str,
        message_id: str,
        cache_key: str,
        path: Path,
        metadata: VideoMetadata,
        loop: bool,
        poster_hint: str,
        cell_size: Size,
        pixel_size: tuple[int, int],
        kitty: bool,
        start_position: float = 0.0,
        audio_output: str | None = None,
        audio_available: bool | None = None,
        parent_death_signal: bool = True,
        on_stop: Callable[[InlineVideoController], None] | None = None,
        on_error: Callable[[InlineVideoController, str], None] | None = None,
        on_silent: Callable[[InlineVideoController], None] | None = None,
    ) -> None:
        self.app = app
        self.message_widget = message_widget
        self.thread_id = thread_id
        self.message_id = message_id
        self.cache_key = cache_key
        self.path = path
        self.metadata = metadata
        self.loop = loop
        self.poster_hint = poster_hint
        self.start_position = max(0.0, start_position)
        self.audio_output = audio_output
        self.audio_available = (
            shutil.which("mpv") is not None
            if audio_available is None
            else audio_available
        )
        self.parent_death_signal = parent_death_signal
        self.on_stop = on_stop
        self.on_error = on_error
        self.on_silent = on_silent
        self.widget = InlineVideoWidget(
            app,
            cell_size=cell_size,
            pixel_size=pixel_size,
            kitty=kitty,
        )
        self.frames: queue.Queue[VideoFrame] = queue.Queue(maxsize=FRAME_QUEUE_SIZE)
        self.stats = PlaybackStats()
        self.reader: FFmpegReader | None = None
        self.audio: AudioClock | None = None
        self._timer = None
        self._hint_timer = None
        self._stopped = False
        self._paused = False
        self._pause_position = self.start_position
        self._pause_started = 0.0
        self._paused_total = 0.0
        self._clock_started = time.monotonic()
        self._last_draw = 0.0
        self._last_hint = 0.0
        self._future_frame: VideoFrame | None = None
        self._drawing_paused = False
        self._silent_notified = False
        self._started_at = time.monotonic()
        self._last_error = ""

    @property
    def stopped(self) -> bool:
        return self._stopped

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def drawing_paused(self) -> bool:
        return self._drawing_paused

    @property
    def silent_notified(self) -> bool:
        return self._silent_notified

    @property
    def duration(self) -> float:
        return max(0.0, self.metadata.duration)

    def matches(self, thread_id: str, message_id: str, cache_key: str) -> bool:
        return (
            self.thread_id == thread_id
            and self.message_id == message_id
            and self.cache_key == cache_key
        )

    def start(self) -> None:
        if self._stopped:
            return
        self._clock_started = time.monotonic()
        self._started_at = self._clock_started
        width = self.widget.pixel_width
        height = self.widget.pixel_height
        args = build_ffmpeg_args(
            self.path,
            width,
            height,
            loop=self.loop,
            start_position=self.start_position,
        )
        try:
            self.reader = FFmpegReader(
                args,
                width=width,
                height=height,
                fps=INLINE_FPS,
                start_position=self.start_position,
                frames=self.frames,
                stats=self.stats,
                parent_death_signal=self.parent_death_signal,
                position_clock=self.absolute_position,
            )
            needs_audio = (
                not self.loop
                and self.metadata.has_audio
                and self.audio_available
            )
            if needs_audio:
                # Start the clock first.  _tick starts ffmpeg after the first
                # IPC position report, avoiding a decoder head start.
                self.audio = AudioClock(
                    self.path,
                    start_position=self.start_position,
                    audio_output=self.audio_output,
                    parent_death_signal=self.parent_death_signal,
                )
                self.audio.start()
            else:
                self.reader.start()
                if not self.loop and self.metadata.has_audio and not self._silent_notified:
                    self._silent_notified = True
                    if self.on_silent is not None:
                        self.on_silent(self)
        except Exception as exc:
            self._fail(str(exc))
            return
        self._timer = self.app.set_interval(1 / 30, self._tick)
        self._hint_timer = self.app.set_interval(
            HINT_INTERVAL_SECONDS, self._update_hint
        )
        self._update_hint()

    def _ensure_reader_started(self) -> None:
        reader = self.reader
        if reader is None or reader.thread is not None or self._stopped:
            return
        if self.audio is not None and not self.audio.ready and not self.audio.error:
            return
        try:
            reader.start()
        except Exception as exc:
            self._fail(str(exc))

    def _monotonic_position(self) -> float:
        if self._paused:
            return self._pause_position
        return self.start_position + max(
            0.0,
            time.monotonic() - self._clock_started - self._paused_total,
        )

    def absolute_position(self) -> float:
        if self.audio is not None and not self.audio.error:
            if not self.audio.ready:
                return self.start_position
            return self.audio.position()
        return self._monotonic_position()

    def position(self) -> float:
        position = self.absolute_position()
        if self.loop and self.duration > 0:
            return position % self.duration
        if self.duration > 0:
            return min(position, self.duration)
        return max(0.0, position)

    def pause(self) -> None:
        if self._stopped or self._paused:
            return
        self._pause_position = self.absolute_position()
        self._paused = True
        self._pause_started = time.monotonic()
        self.widget.cancel_pending()
        if self.audio is not None:
            self.audio.set_paused(True)
        if self.reader is not None:
            self.reader.set_paused(True)
        self._update_hint()

    def resume(self) -> None:
        if self._stopped or not self._paused:
            return
        now = time.monotonic()
        self._paused_total += max(0.0, now - self._pause_started)
        self._paused = False
        if self.audio is not None:
            self.audio.set_paused(False)
        if self.reader is not None:
            self.reader.set_paused(False)
        self._update_hint()

    def toggle_pause(self) -> None:
        if self._paused:
            self.resume()
        else:
            self.pause()

    @property
    def hint_text(self) -> str:
        icon = "⏸" if self._paused else "▶"
        action = "o resume" if self._paused else "o pause"
        total = format_duration(self.duration) if self.duration > 0 else "?"
        return (
            f"{icon} {format_duration(self.position())} / {total}, "
            f"{action}, Esc stop"
        )

    def _update_hint(self) -> None:
        if self._stopped:
            return
        self.message_widget.update_media_hint(self.hint_text)
        self._last_hint = time.monotonic()

    def _is_visible(self) -> bool:
        try:
            region = self.widget.region
            view = self.app.query_one("#conversation")
            viewport = view.scrollable_content_region
            if region.width <= 0 or region.height <= 0:
                return True
            return (
                region.right > viewport.x
                and region.x < viewport.right
                and region.bottom > viewport.y
                and region.y < viewport.bottom
            )
        except Exception:
            return True

    def _drain_frames(self, position: float) -> VideoFrame | None:
        candidate: VideoFrame | None = None
        while True:
            try:
                frame = self.frames.get_nowait()
            except queue.Empty:
                break
            if frame.position < position - LATE_FRAME_SECONDS:
                self.stats.dropped_frames += 1
                continue
            if frame.position > position + FRAME_AHEAD_SECONDS:
                # Keep the earliest future frame: replacing it with a later
                # one would starve the UI while the decoder is ahead.
                if self._future_frame is None:
                    self._future_frame = frame
                elif frame.position < self._future_frame.position:
                    self.stats.dropped_frames += 1
                    self._future_frame = frame
                else:
                    self.stats.dropped_frames += 1
                continue
            candidate = frame
        if self._future_frame is not None:
            frame = self._future_frame
            if frame.position < position - LATE_FRAME_SECONDS:
                self._future_frame = None
                self.stats.dropped_frames += 1
            elif frame.position <= position + FRAME_AHEAD_SECONDS:
                self._future_frame = None
                candidate = frame
        return candidate

    def _tick(self) -> None:
        if self._stopped:
            return
        self._ensure_reader_started()
        if self._stopped:
            return
        position = self.absolute_position()
        if self.audio is not None and self.audio.ended and not self.loop:
            self.stop()
            return
        if (
            not self.loop
            and self.duration > 0
            and position >= self.duration + LATE_FRAME_SECONDS
        ):
            self.stop()
            return
        if self.stats.error and not self._last_error:
            self._last_error = self.stats.error
            self._fail(self.stats.error)
            return
        self._drawing_paused = not self._is_visible()
        if self._drawing_paused:
            self.widget.cancel_pending()
        candidate = self._drain_frames(position)
        now = time.monotonic()
        interval = 0.0 if self.widget.kitty else 1 / FALLBACK_FPS
        if (
            candidate is not None
            and not self._paused
            and not self._drawing_paused
            and now - self._last_draw >= interval
        ):
            self.widget.submit_frame(candidate)
            self._last_draw = now
        if now - self._last_hint >= HINT_INTERVAL_SECONDS:
            self._update_hint()

    def _fail(self, message: str) -> None:
        if self._stopped:
            return
        self._last_error = message
        if self.on_error is not None:
            self.on_error(self, message)
        self.stop()

    def stop(self, *, restore: bool = True) -> None:
        if self._stopped:
            return
        self._stopped = True
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
        if self._hint_timer is not None:
            self._hint_timer.stop()
            self._hint_timer = None
        if self.reader is not None:
            self.reader.stop()
            self.reader = None
        if self.audio is not None:
            self.audio.stop()
            self.audio = None
        self.widget.cleanup()
        if restore:
            self.message_widget.clear_inline_player(self.widget, self.poster_hint)
        if self.on_stop is not None:
            self.on_stop(self)

    def measurements(self) -> dict[str, float | int | str]:
        elapsed = max(0.001, time.monotonic() - self._started_at)
        dropped = self.stats.dropped_frames + self.widget.dropped_frames
        return {
            "elapsed_seconds": elapsed,
            "achieved_fps": self.widget.frames_displayed / elapsed,
            "decoded_frames": self.stats.decoded_frames,
            "displayed_frames": self.widget.frames_displayed,
            "dropped_frames": dropped,
            "bytes_per_second": self.widget.bytes_written / elapsed,
            "frame_bytes_per_second": self.widget.frame_bytes_written / elapsed,
            "queue_size": self.frames.qsize(),
            "error": self._last_error or self.stats.error,
        }


__all__ = [
    "AudioClock",
    "FFmpegReader",
    "INLINE_FPS",
    "InlineVideoController",
    "InlineVideoWidget",
    "PlaybackStats",
    "VideoFrame",
    "build_audio_mpv_args",
    "build_ffmpeg_args",
    "spawn_child",
]
