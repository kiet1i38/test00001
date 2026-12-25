"""Enlarged media viewer: one photo, video, or GIF in a centered modal.

``MediaViewer`` is a :class:`ModalScreen` that shows a single medium as
large as the terminal allows while keeping the chat visible (and dimmed)
around it.  It deliberately does not import ``m_tui.app`` (that would be
circular): everything it needs arrives as constructor arguments or
callbacks, so the app wires it up.

Modes:

- **photo** — the image is decoded off the UI thread through an injected
  async ``photo_loader``; "Loading photo..." shows in a reserved box
  meanwhile.  Left/Right and the mouse wheel step through a group via an
  injected ``on_step`` callback; a stale load never replaces a newer photo.
- **video** — plays with sound from ``start_position`` (ffmpeg reader +
  mpv audio clock, reusing :mod:`m_tui.inline_video` building blocks).
  Space or clicking the picture toggles pause, Left/Right seek 5 s, the
  SeekBar below seeks on press/drag.  At the end the last frame stays on
  screen and Space replays from 0.
- **gif** — loops silently: no SeekBar, no seeking, no pause.

Closing (Escape, ``q`` or a click outside the window) dismisses with a
:class:`MediaViewerResult` so the app can continue inline playback from
the same position.  The mouse press that opened the viewer (the second
click of a double click) never closes it or toggles pause, even when its
release/Click events arrive after the screen opened.  Players are torn
down off the UI thread; an :func:`atexit` backstop guarantees no ffmpeg/
mpv child, thread, temp socket or Kitty image survives the process.
"""

from __future__ import annotations

import asyncio
import atexit
import queue
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from PIL import Image as PILImage
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.geometry import Size
from textual.screen import ModalScreen
from textual.widgets import Static
from textual_image.widget import Image as _StockImageWidget

from .inline_video import (
    FALLBACK_FPS,
    FRAME_AHEAD_SECONDS,
    FRAME_QUEUE_SIZE,
    INLINE_FPS,
    LATE_FRAME_SECONDS,
    AudioClock,
    FFmpegReader,
    InlineVideoWidget,
    PlaybackStats,
    VideoFrame,
    _terminate_process,
    build_ffmpeg_args,
)
from .media import VideoMetadata
from .seek_bar import PauseToggled, SeekBar, SeekRequested

HINT_COLOR = "#86aeb2"
MAX_PHOTO_UPSCALE = 2.0  # a small photo is never enlarged more than 2x
MIN_INNER_WIDTH = 48  # window inner width floor (clamped to what fits)
RESIZE_DEBOUNCE_SECONDS = 0.15
UI_SYNC_SECONDS = 0.1
SEEK_SETTLE_SECONDS = 0.1  # rapid seeks coalesce into one reader restart
SEEK_STEP_SECONDS = 5.0
TICK_SECONDS = 1.0 / 30.0
EXIT_STOP_TIMEOUT = 1.0  # longest wait for player cleanup during app exit

# Chrome around the media inside the window: border (1 cell per side) +
# horizontal padding (1 column per side) + hint line (+ SeekBar for video).
CHROME_COLUMNS = 4
CHROME_ROWS_PHOTO = 3  # border top/bottom + hint
CHROME_ROWS_VIDEO = 4  # + SeekBar row

PhotoLoader = Callable[[str], Awaitable[PILImage.Image]]
"""Async ``item_key -> PIL image``; must decode off the UI thread."""

StepCallback = Callable[[int], Awaitable[tuple[str, str] | None]]
"""Async ``delta -> (item_key, position_text)``; None at the group ends."""


@dataclass(frozen=True)
class MediaViewerResult:
    """What the app needs to continue inline playback after the viewer."""

    item_key: str  # key of the item actually shown when the viewer closed
    kind: str  # "photo" | "video" | "gif"
    position: float  # seconds; 0.0 for photos
    was_playing: bool  # False for photos; True for a looping GIF


# ---------------------------------------------------------------------------
# Player registry: atexit backstop so no child/thread/socket leaks even if
# the off-thread stop task never gets to run (app killed, loop closed).
# ---------------------------------------------------------------------------

_ACTIVE_PLAYERS: set[_ViewerPlayer] = set()
_ACTIVE_LOCK = threading.Lock()


def _register_player(player: _ViewerPlayer) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE_PLAYERS.add(player)


def _unregister_player(player: _ViewerPlayer) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE_PLAYERS.discard(player)


def active_player_count() -> int:
    """Number of viewers players not fully stopped yet (tests/diagnostics)."""
    with _ACTIVE_LOCK:
        return len(_ACTIVE_PLAYERS)


def _stop_all_active_players() -> None:
    with _ACTIVE_LOCK:
        players = list(_ACTIVE_PLAYERS)
    for player in players:
        try:
            player.stop()
        except Exception:
            pass


atexit.register(_stop_all_active_players)

# Off-thread stop tasks must be referenced: an unreferenced asyncio task
# can be garbage collected mid-run.  Done callbacks drop them from the set.
_STOP_TASKS: set[asyncio.Task] = set()


def _spawn_stop_task(func: Callable[[], None]) -> asyncio.Task | None:
    """Run a blocking stop off the UI thread, keeping a task reference.

    Falls back to running inline when there is no running loop (atexit).
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        func()
        return None
    task = loop.create_task(asyncio.to_thread(func))
    _STOP_TASKS.add(task)
    task.add_done_callback(_STOP_TASKS.discard)
    return task


# ---------------------------------------------------------------------------
# Display widgets
# ---------------------------------------------------------------------------


def _safe_tgp_delete(image_id: int) -> str:
    from textual_image._terminal import prepare_terminal_sequence

    return prepare_terminal_sequence(f"\x1b_Ga=d,d=I,i={image_id},q=2\x1b\\")


def _install_safe_tgp_cleanup(renderable: object, app) -> None:
    """Replace textual-image's ambiguous delete with id-scoped deletion.

    Same fix as ``m_tui.app`` applies to its own image widget; duplicated
    here because importing ``m_tui.app`` from this module would be circular.
    """
    if renderable is None or getattr(renderable, "_m_tui_safe_cleanup", False):
        return
    if not hasattr(renderable, "terminal_image_id"):
        return

    def cleanup() -> None:
        image_id = getattr(renderable, "terminal_image_id", None)
        if not image_id:
            return
        sequence = _safe_tgp_delete(int(image_id))
        driver = getattr(app, "_driver", None)
        if driver is not None:
            try:
                driver.write(sequence)
                driver.flush()
            except Exception:
                pass
        else:
            from textual_image.renderable.tgp import _send_tgp_message

            _send_tgp_message(a="d", d="I", i=int(image_id), q=2)
        renderable.terminal_image_id = None

    renderable.cleanup = cleanup  # type: ignore[attr-defined]
    renderable._m_tui_safe_cleanup = True  # type: ignore[attr-defined]


class _ViewerImageWidget(_StockImageWidget, Renderable=_StockImageWidget._Renderable):
    """Photo surface: stock textual-image widget with id-scoped TGP deletes."""

    def render(self):
        renderable = super().render()
        try:
            _install_safe_tgp_cleanup(renderable, self.app)
        except Exception:
            pass
        return renderable

    def on_unmount(self) -> None:
        renderable = getattr(self, "_renderable", None)
        if renderable is not None:
            try:
                renderable.cleanup()
            except Exception:
                pass


class _ViewerVideoWidget(InlineVideoWidget):
    """Video surface inside the modal.

    Direct terminal drawing is disabled: the modal must render through
    Textual so the dimmed chat and the window border stay intact.
    """

    def __init__(self, app, *, cell_size: Size, pixel_size: tuple[int, int], kitty: bool,
                 sixel: bool = False,
                 on_click: Callable[[], None] | None = None) -> None:
        super().__init__(app, cell_size=cell_size, pixel_size=pixel_size, kitty=kitty, sixel=sixel)
        self._on_click_callback = on_click

    def _direct_region(self):
        return None

    def on_click(self, event: events.Click) -> None:
        event.stop()
        if self._on_click_callback is not None:
            self._on_click_callback()


class _ViewerContainer(Vertical):
    """The window box; swallows every click inside so it never closes."""

    def on_click(self, event: events.Click) -> None:
        event.stop()


# ---------------------------------------------------------------------------
# Player: one video/GIF playback owned by the viewer
# ---------------------------------------------------------------------------


class _ViewerPlayer:
    """Owns the ffmpeg reader, mpv audio clock and display widget.

    Reuses the inline player's building blocks but runs its own tick loop
    so the modal can hold the last frame at end-of-video, restart on
    resize and report position/pause state on close.  Stopping is split
    into a fast UI-thread phase (:meth:`stop_ui`) and a slow phase
    (:meth:`stop_blocking`) that joins threads and must run off-thread.
    """

    def __init__(
        self,
        timer_owner,
        widget: _ViewerVideoWidget,
        *,
        path: Path,
        metadata: VideoMetadata,
        loop: bool,
        start_position: float = 0.0,
        audio_output: str | None = None,
        audio_available: bool | None = None,
        parent_death_signal: bool = True,
        start_paused: bool = False,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self._owner = timer_owner
        self.widget = widget
        self.path = path
        self.metadata = metadata
        self.loop = loop
        self.start_position = max(0.0, float(start_position))
        self.audio_output = audio_output
        self.audio_available = (
            shutil.which("mpv") is not None if audio_available is None else audio_available
        )
        self.parent_death_signal = parent_death_signal
        self.on_error = on_error
        self.frames: queue.Queue[VideoFrame] = queue.Queue(maxsize=FRAME_QUEUE_SIZE)
        self.stats = PlaybackStats()
        self.reader: FFmpegReader | None = None
        self.audio: AudioClock | None = None
        self._timer = None
        self._stopped = False
        self._ui_stopped = False
        self._blocking_stopped = False
        self._paused = bool(start_paused)
        self._ended = False
        self._pause_position = self.start_position
        self._pause_started = time.monotonic() if start_paused else 0.0
        self._paused_total = 0.0
        self._clock_started = time.monotonic()
        self._last_draw = 0.0
        self._future_frame: VideoFrame | None = None
        self._seek_preview_pending = bool(start_paused)
        self._pending_seek_target: float | None = None
        self._pending_seek_time = 0.0
        self._last_error = ""
        # Audio-failure fallback: when the audio clock dies mid-playback the
        # monotonic clock takes over, rebased once onto the last audio
        # position so an earlier pause/seek cannot make the position jump.
        self._audio_fallback_rebased = False
        self._retired_audios: list[AudioClock] = []

    # -- state ----------------------------------------------------------

    @property
    def stopped(self) -> bool:
        return self._stopped

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def ended(self) -> bool:
        return self._ended

    @property
    def duration(self) -> float:
        return max(0.0, self.metadata.duration)

    @property
    def seekable(self) -> bool:
        """GIFs loop and cannot seek; real videos can."""
        return not self.loop

    @property
    def error(self) -> str:
        return self._last_error or self.stats.error

    def _monotonic_position(self) -> float:
        if self._paused:
            return self._pause_position
        return self.start_position + max(
            0.0, time.monotonic() - self._clock_started - self._paused_total
        )

    def absolute_position(self) -> float:
        audio = self.audio
        if audio is not None:
            if audio.error:
                # Audio failed: fall back to the monotonic clock, rebased
                # once onto the last audio position.
                self._rebase_monotonic_from_audio()
            elif not audio.ready:
                return self.start_position
            else:
                return audio.position()
        return self._monotonic_position()

    def _rebase_monotonic_from_audio(self) -> None:
        """Rebase the fallback clock onto the last audio position (once).

        Without this, an earlier pause/seek leaves the monotonic clock
        stale and the position jumps when the audio clock dies.
        """
        if self._audio_fallback_rebased:
            return
        self._audio_fallback_rebased = True
        audio = self.audio
        if audio is None:
            return
        last = audio.position()
        now = time.monotonic()
        if self._paused:
            self._pause_position = last
        else:
            self.start_position = last
            self._clock_started = now
            self._paused_total = 0.0

    def position(self) -> float:
        position = self._pause_position if self._paused else self.absolute_position()
        if self.loop and self.duration > 0:
            return position % self.duration
        if self.duration > 0:
            return min(position, self.duration)
        return max(0.0, position)

    # -- lifecycle ------------------------------------------------------

    def _target_fps(self) -> int:
        if self.widget.sixel and self.widget.pixel_width * self.widget.pixel_height > 200_000:
            return 10
        return INLINE_FPS

    def start(self) -> None:
        """Spawn decoder (and audio clock); returns in well under ~50 ms."""
        if self._stopped:
            return
        self._clock_started = time.monotonic()
        width = self.widget.pixel_width
        height = self.widget.pixel_height
        fps = self._target_fps()
        args = build_ffmpeg_args(
            self.path,
            width,
            height,
            fps=fps,
            loop=self.loop,
            start_position=self.start_position,
        )
        try:
            self.reader = FFmpegReader(
                args,
                width=width,
                height=height,
                fps=fps,
                start_position=self.start_position,
                frames=self.frames,
                stats=self.stats,
                parent_death_signal=self.parent_death_signal,
                position_clock=self.absolute_position,
                sixel=self.widget.sixel,
            )
            needs_audio = not self.loop and self.metadata.has_audio and self.audio_available
            if needs_audio:
                # Start the clock first; the tick loop starts ffmpeg once
                # the first IPC position report arrives.
                self.audio = AudioClock(
                    self.path,
                    start_position=self.start_position,
                    audio_output=self.audio_output,
                    parent_death_signal=self.parent_death_signal,
                    duration=self.duration,
                )
                self.audio.start()
                if self._paused:
                    self.audio.set_paused(True)
            else:
                self.reader.start()
        except Exception as exc:
            self._fail(str(exc))
            return
        _register_player(self)
        self._timer = self._owner.set_interval(TICK_SECONDS, self._tick)

    def stop_ui(self) -> None:
        """Fast UI-thread phase: timers, Kitty cleanup, kill signals only."""
        if self._ui_stopped:
            return
        self._ui_stopped = True
        self._stopped = True
        self._pending_seek_target = None
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
        reader = self.reader
        if reader is not None:
            reader._stop.set()
            reader._resume.set()
            process = reader.process
            if process is not None and process.poll() is None:
                try:
                    process.terminate()
                except OSError:
                    pass
        audio = self.audio
        if audio is not None:
            audio._stop.set()
            process = audio.process
            if process is not None and process.poll() is None:
                try:
                    process.terminate()
                except OSError:
                    pass
        self.widget.cleanup()

    def stop_blocking(self) -> None:
        """Slow phase: reap children, join threads, remove the temp socket.

        Must run off the UI thread (joins have multi-second timeouts).
        Idempotent; also called by the atexit backstop.
        """
        if self._blocking_stopped:
            return
        self._blocking_stopped = True
        reader = self.reader
        self.reader = None
        if reader is not None:
            try:
                reader.stop()
            except Exception:
                pass
        audio = self.audio
        self.audio = None
        if audio is not None:
            try:
                audio.stop()
            except Exception:
                pass
        for retired in self._retired_audios:
            try:
                retired.stop()
            except Exception:
                pass
        self._retired_audios.clear()
        _unregister_player(self)

    def stop(self) -> None:
        self.stop_ui()
        self.stop_blocking()

    def _retire_audio(self) -> None:
        """Detach a failed audio clock and stop it off the UI thread.

        The mpv process may still be alive (an IPC failure does not kill
        it), so it must be stopped promptly; the join runs on a worker
        task so the tick never blocks.  The clock stays in
        ``_retired_audios`` so :meth:`stop_blocking` reaps it if the task
        has not run yet.
        """
        audio = self.audio
        self.audio = None
        if audio is None:
            return
        self._retired_audios.append(audio)
        _spawn_stop_task(audio.stop)

    # -- controls -------------------------------------------------------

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

    def resume(self) -> None:
        if self._stopped or not self._paused:
            return
        now = time.monotonic()
        # Rebase the presentation clock on the pause position: a seek made
        # while paused only moved _pause_position, and without a rebase the
        # monotonic clock would fall back to the pre-pause position (or,
        # for a start-paused player, never advance at all).
        self.start_position = self._pause_position
        self._clock_started = now
        self._paused_total = 0.0
        self._paused = False
        self._ended = False
        self._seek_preview_pending = False
        if self.audio is not None:
            self.audio.set_paused(False)
        if self.reader is not None:
            self.reader.set_paused(False)

    def toggle_pause(self) -> None:
        if self._paused:
            self.resume()
        else:
            self.pause()

    def seek_to(self, position: float) -> float:
        """Seek to an absolute position; returns the clamped target.

        No-op for GIFs.  The audio clock seeks immediately; the ffmpeg
        reader restarts on the next tick once the target settles, so rapid
        seeks coalesce.  Pause state is preserved; while paused the first
        frame at the target is shown, then the reader pauses again.
        """
        if self._stopped or not self.seekable:
            return self.position()
        target = max(0.0, float(position))
        if self.duration > 0:
            target = min(target, max(0.0, self.duration - 0.05))
        self._ended = False
        if self.audio is not None:
            self.audio.seek_to(target)
        if self._paused:
            self._pause_position = target
            self._seek_preview_pending = True
        else:
            self.start_position = target
            self._clock_started = time.monotonic()
            self._paused_total = 0.0
        self._pending_seek_target = target
        self._pending_seek_time = time.monotonic()
        return target

    def freeze_at_end(self) -> None:
        """Stop on the last frame: freeze the clock, keep the picture."""
        if self._ended or self._stopped:
            return
        self._ended = True
        end_position = self.duration if self.duration > 0 else self.absolute_position()
        self._pause_position = end_position
        self._paused = True
        self._pause_started = time.monotonic()
        if self.audio is not None:
            self.audio.set_paused(True)
        if self.reader is not None:
            self.reader.set_paused(True)
        # Show the freshest remaining frame so the last frame stays visible.
        last: VideoFrame | None = None
        while True:
            try:
                frame = self.frames.get_nowait()
            except queue.Empty:
                break
            if frame.position <= end_position + LATE_FRAME_SECONDS:
                last = frame
        if last is not None:
            self.widget.submit_frame(last)

    # -- tick loop ------------------------------------------------------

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

    def _drain_frames(self, position: float) -> VideoFrame | None:
        candidate: VideoFrame | None = None
        latest_late: VideoFrame | None = None
        while True:
            try:
                frame = self.frames.get_nowait()
            except queue.Empty:
                break
            if frame.position < position - LATE_FRAME_SECONDS:
                self.stats.dropped_frames += 1
                latest_late = frame
                continue
            if frame.position > position + FRAME_AHEAD_SECONDS:
                if self._future_frame is None or frame.position < self._future_frame.position:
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
                latest_late = frame
            elif frame.position <= position + FRAME_AHEAD_SECONDS:
                self._future_frame = None
                candidate = frame
        if (
            candidate is None
            and latest_late is not None
            and self.widget.sixel
            and (
                self.widget.frames_displayed == 0
                or time.monotonic() - self._last_draw >= 0.25
            )
        ):
            candidate = latest_late
        return candidate

    def _tick(self) -> None:
        if self._stopped:
            return
        # Restart the reader for a settled seek target; rapid seeks
        # coalesce into one restart for the newest target.
        if self._pending_seek_target is not None:
            if time.monotonic() - self._pending_seek_time >= SEEK_SETTLE_SECONDS:
                target = self._pending_seek_target
                self._pending_seek_target = None
                self._restart_reader(target)
                if self._stopped:
                    return
        self._ensure_reader_started()
        if self._stopped:
            return
        position = self.absolute_position()
        if not self.loop:
            if self.audio is not None and self.audio.error:
                # Audio failed mid-playback: keep the video running
                # silently from the last audio position (absolute_position
                # already rebased the fallback clock) instead of jumping
                # to the end.
                self._retire_audio()
            elif self.audio is not None and self.audio.ended:
                self.freeze_at_end()
                return
            if self.duration > 0 and position >= self.duration + LATE_FRAME_SECONDS:
                self.freeze_at_end()
                return
            if (
                self.duration <= 0
                and self.stats.source_ended
                and self.frames.empty()
                and self._future_frame is None
            ):
                self.freeze_at_end()
                return
        if self.stats.error and not self._last_error:
            self._last_error = self.stats.error
            self._fail(self.stats.error)
            return
        candidate = self._drain_frames(position)
        now = time.monotonic()
        interval = 0.0 if (self.widget.kitty or self.widget.sixel) else 1.0 / FALLBACK_FPS
        if candidate is not None and self._paused and self._seek_preview_pending:
            # Paused seek/start: show the first frame at the target, then
            # pause the reader so it does not run ahead.
            self._seek_preview_pending = False
            self.widget.submit_frame(candidate)
            self._last_draw = now
            if self.reader is not None:
                self.reader.set_paused(True)
        elif candidate is not None and not self._paused and now - self._last_draw >= interval:
            self.widget.submit_frame(candidate)
            self._last_draw = now

    def _restart_reader(self, target: float) -> None:
        """Stop the old reader and start a new one at ``target``.

        The old reader gets a kill signal now and is reaped off the UI
        thread; it keeps its own frame queue so the reap cannot discard
        frames of the new reader.
        """
        old_reader = self.reader
        old_queue = self.frames
        self.reader = None
        self.frames = queue.Queue(maxsize=FRAME_QUEUE_SIZE)
        self._future_frame = None
        if old_reader is not None:
            self._retire_reader(old_reader, old_queue)

        width = self.widget.pixel_width
        height = self.widget.pixel_height
        fps = self._target_fps()
        args = build_ffmpeg_args(
            self.path,
            width,
            height,
            fps=fps,
            loop=self.loop,
            start_position=target,
            realtime=False,
        )
        try:
            new_reader = FFmpegReader(
                args,
                width=width,
                height=height,
                fps=fps,
                start_position=target,
                frames=self.frames,
                stats=self.stats,
                parent_death_signal=self.parent_death_signal,
                position_clock=self.absolute_position,
                sixel=self.widget.sixel,
            )
        except Exception as exc:
            self._fail(str(exc))
            return
        self.reader = new_reader
        # When paused, start unpaused so the first frame at the target is
        # decoded; the tick loop pauses the reader after showing it.
        if self._paused and not self._seek_preview_pending:
            new_reader.set_paused(True)
        if self.audio is None or self.audio.ready or self.audio.error:
            try:
                new_reader.start()
            except Exception as exc:
                self._fail(str(exc))

    def _retire_reader(self, reader: FFmpegReader, frames: queue.Queue[VideoFrame]) -> None:
        reader._stop.set()
        reader._resume.set()
        process = reader.process
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
        threading.Thread(
            target=self._reap_reader,
            args=(reader, frames),
            name="m-tui-viewer-reap",
            daemon=True,
        ).start()

    @staticmethod
    def _reap_reader(reader: FFmpegReader, frames: queue.Queue[VideoFrame]) -> None:
        _terminate_process(reader.process)
        if reader.process is not None and reader.process.stdout is not None:
            try:
                reader.process.stdout.close()
            except OSError:
                pass
        thread = reader.thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        while True:
            try:
                frames.get_nowait()
            except queue.Empty:
                break

    def _fail(self, message: str) -> None:
        if self._stopped:
            return
        self._last_error = message
        if self.on_error is not None:
            self.on_error(message)
        self.freeze_at_end()


# ---------------------------------------------------------------------------
# The modal screen
# ---------------------------------------------------------------------------


class MediaViewer(ModalScreen[MediaViewerResult]):
    """Centered enlarged view of one photo, video, or GIF.

    Parameters
    ----------
    kind:
        ``"photo"``, ``"video"`` or ``"gif"``.
    item_key:
        Stable key of the shown item (e.g. the media cache key); reported
        back in :class:`MediaViewerResult`.
    photo_loader:
        Photo mode only: async ``item_key -> PIL.Image``.  Must decode off
        the UI thread (e.g. via ``run_off_ui``).  Raises on failure.
    position_text:
        Photo mode: e.g. ``"2/5"`` shown in the hint line.
    on_step:
        Photo mode: async ``delta -> (item_key, position_text) | None``
        stepping through a group; None at the ends.
    path, metadata:
        Video/GIF mode: cache path and probed metadata.
    start_position:
        Video/GIF mode: position in seconds to start from.
    start_paused:
        Video mode: decode the first frame at ``start_position`` but stay paused.
    audio_output:
        mpv audio output (``"null"`` in tests); None uses the default.
    kitty:
        True when the terminal supports the Kitty graphics protocol.
    cell_pixel_size:
        ``(width, height)`` of one terminal cell in pixels; None auto-
        detects via textual-image (inject it in tests for determinism).
    """

    CSS = """
    MediaViewer { align: center middle; background: #071418 90%; }
    MediaViewer #viewer-container {
        width: auto; height: auto;
        background: #0b2227; border: round #5eead4; padding: 0 1;
    }
    MediaViewer #viewer-media-placeholder {
        color: #86aeb2; text-align: center; content-align: center middle;
    }
    MediaViewer #viewer-hint {
        height: 1; color: #86aeb2; text-align: center;
    }
    """

    BINDINGS = [
        Binding("escape", "close", "Close", show=False),
        Binding("q", "force_close", "Close", show=False),
        Binding("ctrl+q", "quit_app", "Quit", show=False),
        Binding("space", "toggle_pause", "Pause", show=False),
        Binding("left", "step_left", "Previous", show=False),
        Binding("right", "step_right", "Next", show=False),
    ]

    def __init__(
        self,
        *,
        kind: str,
        item_key: str,
        photo_loader: PhotoLoader | None = None,
        position_text: str = "",
        on_step: StepCallback | None = None,
        path: Path | None = None,
        metadata: VideoMetadata | None = None,
        start_position: float = 0.0,
        start_paused: bool = False,
        audio_output: str | None = None,
        audio_available: bool | None = None,
        kitty: bool = False,
        sixel: bool = False,
        cell_pixel_size: tuple[int, int] | None = None,
        parent_death_signal: bool = True,
    ) -> None:
        super().__init__()
        if kind not in ("photo", "video", "gif"):
            raise ValueError(f"unknown media kind: {kind!r}")
        if kind == "photo" and photo_loader is None:
            raise ValueError("photo mode requires a photo_loader")
        if kind in ("video", "gif") and (path is None or metadata is None):
            raise ValueError(f"{kind} mode requires path and metadata")
        self._kind = kind
        self._item_key = item_key
        self._photo_loader = photo_loader
        self._position_text = position_text
        self._on_step = on_step
        self._path = path
        self._metadata = metadata
        self._start_position = max(0.0, float(start_position))
        self._start_paused = bool(start_paused) and kind == "video"
        self._audio_output = audio_output
        self._audio_available = audio_available
        self._kitty = kitty
        self._sixel = sixel and not kitty
        self._parent_death_signal = parent_death_signal
        if cell_pixel_size is None:
            from textual_image._terminal import get_cell_size

            try:
                cell = get_cell_size()
                cell_pixel_size = (max(1, cell.width), max(1, cell.height))
            except Exception:
                cell_pixel_size = (10, 20)
        self._cell_px = (max(1, int(cell_pixel_size[0])), max(1, int(cell_pixel_size[1])))

        self._loop = kind == "gif"
        self._container: _ViewerContainer | None = None
        self._media_widget = None
        self._seek_bar: SeekBar | None = None
        self._hint: Static | None = None
        self._player: _ViewerPlayer | None = None
        self._photo_image: PILImage.Image | None = None
        self._media_state = "loading"  # loading | ready | error
        self._media_cells: tuple[int, int] = (1, 1)
        self._inner_w = 1
        self._load_generation = 0
        self._load_task: asyncio.Task | None = None
        self._stepping = False
        self._pending_position_text = position_text
        self._error_text = ""
        # Opening-gesture guard: the press that opened this screen may
        # deliver its MouseUp/Click after the screen mounted.  Those events
        # are swallowed until the first genuine MouseDown arrives.
        self._swallow_until_press = True
        self._close_started = False
        self._resize_timer = None
        self._ui_timer = None

    # -- composition ----------------------------------------------------

    def compose(self) -> ComposeResult:
        with _ViewerContainer(id="viewer-container"):
            if self._kind == "photo":
                yield Static("Loading photo...", id="viewer-media-placeholder", markup=False)
            if self._kind == "video":
                self._seek_bar = SeekBar()
                yield self._seek_bar
            self._hint = Static("", id="viewer-hint", markup=False)
            yield self._hint

    def on_mount(self) -> None:
        self._container = self.query_one("#viewer-container", _ViewerContainer)
        if self._kind == "photo":
            self._media_widget = self.query_one("#viewer-media-placeholder", Static)
            self._apply_box()
            self._start_photo_load(self._item_key, self._position_text)
        else:
            self._start_video(
                position=self._start_position, paused=self._start_paused
            )
            self._ui_timer = self.set_interval(UI_SYNC_SECONDS, self._sync_ui)

    async def on_unmount(self) -> None:
        # App exit with the viewer still open: clean up without dismiss.
        if not self._close_started:
            self._close_started = True
            self._cleanup_resources()
        if not self._app_is_exiting():
            # A normal close already handed the blocking phase to a task;
            # waiting here would only delay the next screen.
            return
        # The process is going away: let the off-thread stop finish reaping
        # mpv/ffmpeg children before the loop closes, bounded so a stuck
        # join cannot hang the exit.
        pending = [task for task in _STOP_TASKS if not task.done()]
        if pending:
            await asyncio.wait(pending, timeout=EXIT_STOP_TIMEOUT)

    def _app_is_exiting(self) -> bool:
        """True while the app is shutting down (Textual clears ``running``)."""
        app = self.app
        if getattr(app, "_shutting_down", False):
            return True
        return not app.is_running

    # -- layout ---------------------------------------------------------

    def _media_pixel_size(self) -> tuple[int, int]:
        """Pixel dimensions used for the aspect ratio of the media box."""
        if self._kind == "photo":
            if self._photo_image is not None:
                return self._photo_image.size
            return (4, 3)  # reserved box while loading / on error
        width = self._metadata.width if self._metadata else 0
        height = self._metadata.height if self._metadata else 0
        if width <= 0 or height <= 0:
            return (16, 9)
        return (width, height)

    def _compute_media_cells(self) -> tuple[int, int]:
        """Largest media cell box that fits the window rules.

        Also stores ``_inner_w``: the window's inner width, which is at
        least ``min(MIN_INNER_WIDTH, available)`` so a portrait medium in
        a wide terminal still gets a readable hint line and SeekBar.  The
        picture itself keeps its aspect and is centred inside that width.
        """
        screen_w = max(1, self.size.width)
        screen_h = max(1, self.size.height)
        margin_x = 2 if screen_w >= 40 else (1 if screen_w >= 24 else 0)
        margin_y = 1 if screen_h >= 14 else 0
        max_box_w = max(1, min(int(screen_w * 0.9), screen_w - 2 * margin_x))
        max_box_h = max(1, min(int(screen_h * 0.9), screen_h - 2 * margin_y))
        chrome_h = CHROME_ROWS_VIDEO if self._kind == "video" else CHROME_ROWS_PHOTO
        avail_w = max(1, max_box_w - CHROME_COLUMNS)
        avail_h = max(1, max_box_h - chrome_h)

        cell_w, cell_h = self._cell_px
        pix_w, pix_h = self._media_pixel_size()
        # Cells wide per cell tall for square pixels.
        cell_aspect = (pix_w * cell_h) / (pix_h * cell_w)
        cap_w, cap_h = avail_w, avail_h
        if self._kind == "photo" and self._photo_image is not None:
            # Never upscale a small photo more than 2x (floor keeps the
            # displayed pixel size within the cap despite cell rounding).
            cap_w = min(cap_w, max(1, int(MAX_PHOTO_UPSCALE * pix_w / cell_w)))
            cap_h = min(cap_h, max(1, int(MAX_PHOTO_UPSCALE * pix_h / cell_h)))
        width = max(1, min(avail_w, cap_w))
        height = max(1, round(width / cell_aspect))
        if height > min(avail_h, cap_h):
            height = max(1, min(avail_h, cap_h))
            width = max(1, round(height * cell_aspect))
        width = max(1, min(width, avail_w))
        height = max(1, min(height, avail_h))
        self._inner_w = max(width, min(MIN_INNER_WIDTH, avail_w))
        return width, height

    def _apply_box(self) -> None:
        """Recompute and apply the media box, SeekBar and hint widths."""
        width, height = self._compute_media_cells()
        self._media_cells = (width, height)
        inner_w = self._inner_w
        media = self._media_widget
        if media is not None:
            media.styles.width = width
            media.styles.height = height
            # Centre a narrower picture inside the inner width; the empty
            # area beside it belongs to the container, so clicks there
            # count as inside the window.
            pad = max(0, inner_w - width)
            left = pad // 2
            # styles.margin is (top, right, bottom, left); the per-side
            # setters are read-only in Textual.
            media.styles.margin = (0, pad - left, 0, left)
        if self._seek_bar is not None:
            self._seek_bar.styles.width = inner_w
        if self._hint is not None:
            self._hint.styles.width = max(1, inner_w)
        self._update_hint()

    def on_resize(self, event: events.Resize) -> None:
        if self._close_started:
            return
        if self._resize_timer is not None:
            self._resize_timer.stop()
        self._resize_timer = self.set_timer(
            RESIZE_DEBOUNCE_SECONDS, self._apply_resize
        )

    def _apply_resize(self) -> None:
        self._resize_timer = None
        if self._close_started:
            return
        if self._kind == "photo":
            self._apply_box()
            return
        new_cells = self._compute_media_cells()
        player = self._player
        if player is None or new_cells == self._media_cells:
            self._apply_box()
            return
        # The video surface has a fixed cell size: restart the player at
        # the new size, keeping position and pause state.
        position = player.position()
        paused = player.paused
        ended = player.ended
        self._player = None
        self._stop_player_offthread(player)
        self._start_video(position=position, paused=paused)
        if ended and self._player is not None:
            self._player.freeze_at_end()

    # -- photo mode -----------------------------------------------------

    def _start_photo_load(self, item_key: str, position_text: str) -> None:
        self._load_generation += 1
        generation = self._load_generation
        self._pending_position_text = position_text
        if self._photo_image is None:
            self._media_state = "loading"
            self._show_placeholder("Loading photo...")
        task = asyncio.create_task(self._load_photo(item_key, generation))
        self._load_task = task

    async def _load_photo(self, item_key: str, generation: int) -> None:
        loader = self._photo_loader
        if loader is None:
            return
        try:
            image = await loader(item_key)
        except Exception as exc:
            if generation != self._load_generation or self._close_started:
                return
            self._media_state = "error"
            message = f"Could not load photo: {exc}"
            if self._photo_image is None:
                self._show_placeholder(message)
            else:
                self._error_text = message
                self._update_hint()
            return
        if generation != self._load_generation or self._close_started:
            return  # a newer load superseded this one
        self._photo_image = image
        self._item_key = item_key
        self._position_text = self._pending_position_text
        self._media_state = "ready"
        self._error_text = ""
        self._swap_media_widget(_ViewerImageWidget(image))
        self._apply_box()

    def _show_placeholder(self, message: str) -> None:
        placeholder = self._media_widget
        if not isinstance(placeholder, Static) or placeholder.id != "viewer-media-placeholder":
            placeholder = Static(message, id="viewer-media-placeholder", markup=False)
            self._swap_media_widget(placeholder)
        else:
            placeholder.update(Text(message, style=HINT_COLOR))
        self._apply_box()

    async def _step(self, delta: int) -> None:
        if (
            self._kind != "photo"
            or self._on_step is None
            or self._stepping
            or self._close_started
        ):
            return
        self._stepping = True
        try:
            result = await self._on_step(delta)
        finally:
            self._stepping = False
        if result is None or self._close_started:
            return
        new_key, position_text = result
        self._start_photo_load(new_key, position_text)

    # -- video/GIF mode ---------------------------------------------------

    def _start_video(self, *, position: float, paused: bool) -> None:
        width, height = self._compute_media_cells()
        self._media_cells = (width, height)
        cell_w, cell_h = self._cell_px
        pixel_size = (max(1, width * cell_w), max(1, height * cell_h))
        widget = _ViewerVideoWidget(
            self.app,
            cell_size=Size(width, height),
            pixel_size=pixel_size,
            kitty=self._kitty,
            sixel=self._sixel,
            on_click=self._on_media_click,
        )
        self._swap_media_widget(widget)
        assert self._path is not None and self._metadata is not None
        player = _ViewerPlayer(
            self,
            widget,
            path=self._path,
            metadata=self._metadata,
            loop=self._loop,
            start_position=position,
            audio_output=self._audio_output,
            audio_available=self._audio_available,
            parent_death_signal=self._parent_death_signal,
            start_paused=paused,
            on_error=self._on_player_error,
        )
        self._player = player
        player.start()
        self._apply_box()
        self._sync_ui()

    def _on_player_error(self, message: str) -> None:
        self._error_text = message
        self._update_hint()

    def _on_media_click(self) -> None:
        if self._swallow_until_press:
            return
        if self._kind == "video":
            self._toggle_pause()

    def _toggle_pause(self) -> None:
        player = self._player
        if player is None or self._kind != "video":
            return
        if player.ended:
            # Replay from 0: the audio clock is gone at EOF, so restart.
            self._player = None
            self._stop_player_offthread(player)
            self._start_video(position=0.0, paused=False)
            return
        player.toggle_pause()
        self._sync_ui()

    def _seek_by(self, delta: float) -> None:
        player = self._player
        if player is None or not player.seekable:
            return
        player.seek_to(player.position() + delta)
        self._sync_ui()

    def _sync_ui(self) -> None:
        player = self._player
        if player is None:
            return
        if self._seek_bar is not None:
            self._seek_bar.update_state(
                player.position(),
                player.duration,
                playing=not player.paused and not player.ended,
            )
        self._update_hint()

    # -- hint line ------------------------------------------------------

    def _hint_text(self) -> str:
        if self._kind == "photo":
            if self._error_text:
                return f"{self._error_text} | Esc closes"
            parts = []
            if self._position_text:
                parts.append(self._position_text)
            if self._on_step is not None:
                parts.append("Left/Right/wheel step")
            parts.append("Esc closes")
            return " | ".join(parts)
        if self._kind == "gif":
            return "GIF loops silently | Esc closes"
        if self._error_text:
            return f"Playback error: {self._error_text} | Esc closes"
        player = self._player
        if player is not None and player.ended:
            return "Ended | Space replays | Esc closes"
        if player is not None and player.paused:
            return "Paused | Space/click resumes | Left/Right seek 5s | Esc closes"
        return "Space/click pauses | Left/Right seek 5s | Esc closes"

    def _update_hint(self) -> None:
        if self._hint is None:
            return
        width = max(1, self._inner_w)
        text = self._hint_text()
        if len(text) > width:
            text = text[: max(1, width - 1)] + "…"
        self._hint.update(Text(text, style=HINT_COLOR))

    # -- widgets swaps ----------------------------------------------------

    def _swap_media_widget(self, new_widget) -> None:
        old = self._media_widget
        self._media_widget = new_widget
        container = self._container
        if container is None:
            return
        if old is not None and old.parent is container:
            container.mount(new_widget, before=old)
            old.remove()
        else:
            anchor = self._seek_bar if self._seek_bar is not None else self._hint
            container.mount(new_widget, before=anchor)

    # -- keys -------------------------------------------------------------

    async def action_step_left(self) -> None:
        if self._kind == "photo":
            await self._step(-1)
        elif self._kind == "video":
            self._seek_by(-SEEK_STEP_SECONDS)

    async def action_step_right(self) -> None:
        if self._kind == "photo":
            await self._step(1)
        elif self._kind == "video":
            self._seek_by(SEEK_STEP_SECONDS)

    def action_toggle_pause(self) -> None:
        self._toggle_pause()

    def action_close(self) -> None:
        # Escape during a SeekBar drag cancels only the drag.
        if self._seek_bar is not None and self._seek_bar.dragging:
            self._seek_bar.cancel_drag()
            return
        self._begin_close()

    def action_force_close(self) -> None:
        self._begin_close()

    def action_quit_app(self) -> None:
        """Ctrl+q quits the whole app; a modal screen hides the app binding."""
        self.app.exit()

    async def on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        if self._kind == "photo" and self._on_step is not None:
            event.stop()
            await self._step(1)

    async def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        if self._kind == "photo" and self._on_step is not None:
            event.stop()
            await self._step(-1)

    # -- mouse ------------------------------------------------------------

    def on_mouse_down(self, event: events.MouseDown) -> None:
        # The first press that reaches the screen ends the opening-gesture
        # guard; every later click is treated as genuine.
        self._swallow_until_press = False

    def on_mouse_up(self, event: events.MouseUp) -> None:
        if self._swallow_until_press:
            event.stop()

    def on_click(self, event: events.Click) -> None:
        # Clicks inside the window never reach the screen (the container
        # stops them); a click that arrives here is outside the window.
        event.stop()
        if self._swallow_until_press:
            return
        self._begin_close()

    def on_seek_bar_seek_requested(self, message: SeekRequested) -> None:
        player = self._player
        if player is None or not player.seekable:
            return
        player.seek_to(message.position)
        self._sync_ui()

    def on_seek_bar_pause_toggled(self, message: PauseToggled) -> None:
        self._toggle_pause()

    # -- closing ----------------------------------------------------------

    def _build_result(self) -> MediaViewerResult:
        if self._kind == "photo":
            return MediaViewerResult(self._item_key, "photo", 0.0, False)
        player = self._player
        if player is None:
            return MediaViewerResult(self._item_key, self._kind, self._start_position, False)
        position = player.position()
        if player.duration > 0:
            position = min(position, player.duration)
        was_playing = not player.paused and not player.ended and not player.stopped
        return MediaViewerResult(self._item_key, self._kind, position, was_playing)

    def _begin_close(self) -> None:
        if self._close_started:
            return
        self._close_started = True
        result = self._build_result()
        self._cleanup_resources()
        self.dismiss(result)

    def _cleanup_resources(self) -> None:
        task = self._load_task
        self._load_task = None
        if task is not None:
            task.cancel()
        if self._ui_timer is not None:
            self._ui_timer.stop()
            self._ui_timer = None
        if self._resize_timer is not None:
            self._resize_timer.stop()
            self._resize_timer = None
        player = self._player
        self._player = None
        if player is not None:
            self._stop_player_offthread(player)

    def _stop_player_offthread(self, player: _ViewerPlayer) -> None:
        # Fast phase on the UI thread (timers, Kitty deletes, kill signals),
        # then the joining/reaping phase off-thread so the UI never blocks.
        player.stop_ui()
        _spawn_stop_task(player.stop_blocking)


__all__ = [
    "MediaViewer",
    "MediaViewerResult",
    "PhotoLoader",
    "StepCallback",
    "active_player_count",
]
