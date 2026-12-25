"""View-once photos: labels, confirmation, and one-shot opening.

A received view-once photo reaches the app as a label message whose
``view_once`` field is ``available`` or ``opened``; the picture itself only
exists after the helper downloads it, tells the sender, and hands it over
once.  Nothing here caches, saves, or re-requests that picture: a failure or
a timeout after the request was sent is reported and never retried.

The confirm dialog follows :class:`~m_tui.actions.ConfirmUnsendDialog`: Cancel
has the focus, Enter runs the focused button, and Esc cancels.  The picture is
shown by :class:`~m_tui.view_once_viewer.ViewOnceViewer`.
"""

from __future__ import annotations

import asyncio
import atexit
import io
import os
import tempfile
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image as PILImage
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Static

from .media import (
    MAX_IMAGE_PIXELS,
    VIEWER_IMAGE_MAX_PX,
    MediaError,
    _TRANSPOSE_MAP,
    _read_orientation,
    ffmpeg_available,
    mpv_available,
    probe_video_metadata,
    run_off_ui,
)
from .media_viewer import MediaViewer
from .models import Message
from .view_once_viewer import ViewOnceViewer

# Labels the helper uses verbatim; the media is never part of a message.
VIEW_ONCE_PHOTO_LABEL = "[View-once photo: open in Messenger]"
VIEW_ONCE_PHOTO_OPENED_LABEL = "[View-once photo: opened]"
REPLAY_PHOTO_LABEL = "[Replay photo: open in Messenger]"
REPLAY_PHOTO_OPENED_LABEL = "[Replay photo: opened]"
VIEW_ONCE_VIDEO_LABEL = "[View-once video: open in Messenger]"
VIEW_ONCE_VIDEO_OPENED_LABEL = "[View-once video: opened]"
REPLAY_VIDEO_LABEL = "[Replay video: open in Messenger]"
REPLAY_VIDEO_OPENED_LABEL = "[Replay video: opened]"

# What a chat row shows instead of the label when ``o`` can open it here.
VIEW_ONCE_PHOTO_PRESS_LABEL = "[View-once photo: press o to open]"
REPLAY_PHOTO_PRESS_LABEL = "[Replay photo: press o to open]"
VIEW_ONCE_VIDEO_PRESS_LABEL = "[View-once video: press o to open]"
REPLAY_VIDEO_PRESS_LABEL = "[Replay video: press o to open]"

# Labels that only Messenger can open.
OTHER_VIEW_ONCE_LABELS = frozenset(
    {
        "[View-once message: open in Messenger]",
        "[Replay message: open in Messenger]",
    }
)

MODE_AVAILABLE = "available"
MODE_OPENED = "opened"
MODE_BLOCKED = "blocked"

ALREADY_OPENED_TEXT = "Already opened."
MESSENGER_ONLY_TEXT = "This photo can only be opened in Messenger."
MESSENGER_ONLY_VIDEO_TEXT = "This video can only be opened in Messenger."
CANCELLED_TEXT = "Open cancelled; nothing was sent."
OPENING_TEXT = "Opening..."
COULD_NOT_SHOW_TEXT = "The view-once photo was opened but cannot be shown in this chat."
COULD_NOT_DISPLAY_TEXT = "The view-once photo was opened but could not be displayed."
CLOSED_TEXT = "View-once photo closed; nothing was saved."
CLOSED_VIDEO_TEXT = "View-once video closed; nothing was saved."

_PHOTO_LABELS = frozenset(
    {
        VIEW_ONCE_PHOTO_LABEL,
        VIEW_ONCE_PHOTO_OPENED_LABEL,
        REPLAY_PHOTO_LABEL,
        REPLAY_PHOTO_OPENED_LABEL,
    }
)
_VIDEO_LABELS = frozenset(
    {
        VIEW_ONCE_VIDEO_LABEL,
        VIEW_ONCE_VIDEO_OPENED_LABEL,
        REPLAY_VIDEO_LABEL,
        REPLAY_VIDEO_OPENED_LABEL,
    }
)
_OPENED_LABELS = frozenset(
    {
        VIEW_ONCE_PHOTO_OPENED_LABEL,
        REPLAY_PHOTO_OPENED_LABEL,
        VIEW_ONCE_VIDEO_OPENED_LABEL,
        REPLAY_VIDEO_OPENED_LABEL,
    }
)
_AVAILABLE_LABELS = frozenset(
    {
        VIEW_ONCE_PHOTO_LABEL,
        REPLAY_PHOTO_LABEL,
        VIEW_ONCE_VIDEO_LABEL,
        REPLAY_VIDEO_LABEL,
    }
)
_REPLAY_LABELS = frozenset(
    {
        REPLAY_PHOTO_LABEL,
        REPLAY_PHOTO_OPENED_LABEL,
        REPLAY_VIDEO_LABEL,
        REPLAY_VIDEO_OPENED_LABEL,
    }
)

# Helper label -> the label the app shows once it can open the media.
_PRESS_LABELS = {
    VIEW_ONCE_PHOTO_LABEL: VIEW_ONCE_PHOTO_PRESS_LABEL,
    REPLAY_PHOTO_LABEL: REPLAY_PHOTO_PRESS_LABEL,
    VIEW_ONCE_VIDEO_LABEL: VIEW_ONCE_VIDEO_PRESS_LABEL,
    REPLAY_VIDEO_LABEL: REPLAY_VIDEO_PRESS_LABEL,
}

_FORMAT_FOR_MIME = {
    "image/png": "PNG",
    "image/jpeg": "JPEG",
    "image/webp": "WEBP",
}

_VIDEO_EXT_FOR_MIME = {
    "video/mp4": ".mp4",
    "video/webm": ".webm",
}

_TEMP_VIEW_ONCE_PATHS: set[Path] = set()


def _cleanup_temp_video(path: Path | None) -> None:
    """Securely remove a temporary view-once video file and its private dir."""
    if path is None:
        return
    _TEMP_VIEW_ONCE_PATHS.discard(path)
    parent = path.parent
    try:
        if path.exists():
            try:
                size = path.stat().st_size
                if size > 0:
                    with path.open("r+b") as stream:
                        stream.write(b"\x00" * min(size, 65536))
                        stream.flush()
            except OSError:
                pass
            path.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        parent.rmdir()
    except OSError:
        pass


def _cleanup_all_temp_videos() -> None:
    for path in list(_TEMP_VIEW_ONCE_PATHS):
        _cleanup_temp_video(path)


atexit.register(_cleanup_all_temp_videos)


def _write_temp_view_once_video(data: bytes, mime: str) -> Path:
    """Write decrypted view-once video bytes into a private 0700/0600 temp file."""
    ext = _VIDEO_EXT_FOR_MIME.get(mime)
    if ext is None or not data:
        raise MediaError("the video type is not supported")
    directory = Path(tempfile.mkdtemp(prefix="m-tui-vo-"))
    try:
        if os.name != "nt":
            os.chmod(directory, 0o700)
    except OSError:
        pass
    target = directory / f"viewonce{ext}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(str(target), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
    except BaseException:
        _cleanup_temp_video(target)
        raise
    _TEMP_VIEW_ONCE_PATHS.add(target)
    return target


def is_view_once_photo(message: Message) -> bool:
    """True for a view-once photo label, opened or not, replay or not."""
    return message.text in _PHOTO_LABELS


def is_view_once_video(message: Message) -> bool:
    """True for a view-once video label, opened or not, replay or not."""
    return message.text in _VIDEO_LABELS


def is_replay_photo(message: Message) -> bool:
    """True for the replay flavour of a view-once photo or video label."""
    return message.text in _REPLAY_LABELS


def photo_open_mode(message: Message) -> str:
    """Return how ``o`` should treat this message.

    ``"available"`` when the helper can still open it, ``"opened"`` when it
    was already opened here, ``"blocked"`` when the label says it is a
    view-once photo but the helper holds no picture for it, and ``""`` when
    the message is not a view-once photo at all.
    """
    if message.unsent or not message.id:
        return ""
    if message.text in _OPENED_LABELS:
        return MODE_OPENED
    if message.text in _AVAILABLE_LABELS:
        return MODE_AVAILABLE if message.view_once == MODE_AVAILABLE else MODE_BLOCKED
    return ""


def display_text(message: Message) -> str:
    """The text the app shows for ``message`` in a chat row or a quote.

    ``Message.text`` always keeps the helper's label, because
    :func:`photo_open_mode` and the payload code compare it.  Only what the
    app displays says that ``o`` opens the picture here, and only while
    :func:`photo_open_mode` lets it: a label the helper cannot open keeps the
    helper's own wording.
    """
    text = str(message.text)
    press = _PRESS_LABELS.get(text)
    if press is None or photo_open_mode(message) != MODE_AVAILABLE:
        return text
    return press


def decode_view_once_image(data: bytes, mime: str) -> PILImage.Image:
    """Decode picture bytes held in memory, with the safe-load limits.

    The same rules as :func:`m_tui.media.load_image_safely` apply: the pixel
    count is capped before decoding, DecompressionBomb warnings are errors,
    and EXIF orientation is applied.  The result is downscaled to the viewer
    box so a full-size photo never stays resident.  Nothing touches the disk.
    """
    expected = _FORMAT_FOR_MIME.get(mime)
    if expected is None:
        raise MediaError("the photo type is not supported")
    if not data:
        raise MediaError("the photo was empty")
    source = io.BytesIO(data)
    with warnings.catch_warnings():
        warnings.simplefilter("error", PILImage.DecompressionBombWarning)
        try:
            with PILImage.open(source) as raw:
                if raw.format != expected:
                    raise MediaError("the photo does not match its declared type")
                width, height = raw.size
                if width * height > MAX_IMAGE_PIXELS:
                    raise MediaError(
                        f"image is too large to decode: {width}x{height} pixels "
                        f"exceeds the {MAX_IMAGE_PIXELS} pixel limit"
                    )
                orientation = _read_orientation(raw)
                raw.load()
                image = raw.copy()
        except PILImage.DecompressionBombWarning as exc:
            raise MediaError(f"image exceeds safe decode limits: {exc}") from exc
        except MediaError:
            raise
        except Exception as exc:
            raise MediaError(f"cannot decode image: {exc}") from exc
        finally:
            source.close()
    image.thumbnail(VIEWER_IMAGE_MAX_PX, PILImage.Resampling.LANCZOS)
    method = _TRANSPOSE_MAP.get(orientation)
    if method is not None:
        image = image.transpose(method)
    return image


class ViewOnceConfirmDialog(ModalScreen[bool]):
    """Confirm opening a view-once photo, with Cancel focused by default."""

    CSS = """
    ViewOnceConfirmDialog {
        align: center middle;
        background: #071418 80%;
    }

    ViewOnceConfirmDialog #view-once-dialog {
        width: 64;
        max-width: 100%;
        height: auto;
        padding: 1 1 0 1;
        background: #0b2227;
        border: round #28545a;
    }

    ViewOnceConfirmDialog #view-once-title {
        height: 1;
        color: #5eead4;
        text-style: bold;
    }

    ViewOnceConfirmDialog #view-once-body {
        height: auto;
        max-height: 6;
        margin-top: 1;
        color: #e6f4f3;
        overflow-y: auto;
    }

    ViewOnceConfirmDialog #view-once-buttons {
        height: 3;
        margin-top: 1;
        align-horizontal: right;
    }

    ViewOnceConfirmDialog #view-once-buttons Button {
        min-width: 14;
        margin-left: 1;
        background: #123a3e;
        color: #d7e6e8;
        border-top: tall #28545a;
        border-bottom: tall #1d4a4f;
        text-style: none;
    }

    ViewOnceConfirmDialog #view-once-buttons Button:focus {
        background: #5eead4;
        color: #071418;
        text-style: bold;
        border-top: tall #99f6e4;
        border-bottom: tall #2f6f73;
    }

    ViewOnceConfirmDialog #cancel {
        background: #123a3e;
        color: #d7e6e8;
    }

    ViewOnceConfirmDialog #confirm {
        background: #14343a;
        color: #99f6e4;
        border-top: tall #28545a;
        border-bottom: tall #1d4a4f;
    }

    ViewOnceConfirmDialog #confirm:focus {
        background: #5eead4;
        color: #071418;
        text-style: bold;
    }

    ViewOnceConfirmDialog #view-once-help {
        height: 1;
        color: #86aeb2;
    }
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    def __init__(
        self,
        *,
        sender: str,
        replay: bool = False,
        video: bool = False,
        replays_left: int | None = None,
    ) -> None:
        super().__init__()
        self.sender = sender
        self.replay = replay
        self.video = video
        # Openings left after the last opening this session saw; None when
        # this session has not opened the media, so the count is unknown.
        self.replays_left = replays_left
        # Resolved with the user's answer as soon as the screen closes, so the
        # caller never depends on the app's modal callback running.
        self.decision: asyncio.Future[bool] | None = None

    def body_text(self) -> str:
        """The warning shown above the buttons; true after a restart too."""
        noun = "video" if self.video else "photo"
        if not self.replay:
            allowance = "You can open it once."
        elif self.replays_left is None:
            # A restart forgets how many openings were used, so the count is
            # never promised here.
            allowance = f"This {noun} allows a replay."
        elif self.replays_left >= 2:
            allowance = "You can open it once more after this."
        else:
            allowance = "You can open it once."
        return f"{allowance} {self.sender} will be told you opened it."

    def compose(self) -> ComposeResult:
        title = "Open view-once video?" if self.video else "Open view-once photo?"
        with Vertical(id="view-once-dialog"):
            yield Static(title, id="view-once-title", markup=False)
            yield Static(
                Text(self.body_text(), style="#e6f4f3"),
                id="view-once-body",
                markup=False,
            )
            with Horizontal(id="view-once-buttons"):
                yield Button("Cancel", id="cancel", variant="primary")
                yield Button("Open", id="confirm")
            yield Static(
                "Enter chooses the focused button | Esc cancel",
                id="view-once-help",
                markup=False,
            )

    def on_mount(self) -> None:
        self.query_one("#cancel", Button).focus()

    def dismiss(self, result: bool | None = True) -> None:
        """Close the dialog and hand the answer to whoever is waiting."""
        if self.decision is not None and not self.decision.done():
            self.decision.set_result(bool(result))
        super().dismiss(result)

    def on_unmount(self) -> None:
        # Closing some other way (a chat change, shutdown) is never a yes.
        if self.decision is not None and not self.decision.done():
            self.decision.set_result(False)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            event.stop()
            self.dismiss(False)
        elif event.button.id == "confirm":
            event.stop()
            self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)


@dataclass
class ViewOnceState:
    """Session state for view-once openings, kept on the app object."""

    busy: bool = False
    # Openings left after the last open of a replay photo, per message.
    replays: dict[tuple[str, str], int] = field(default_factory=dict)


def state_for(app: object) -> ViewOnceState:
    """Return the app's view-once state, creating it on first use."""
    state = getattr(app, "_view_once_state", None)
    if not isinstance(state, ViewOnceState):
        state = ViewOnceState()
        setattr(app, "_view_once_state", state)
    return state


def error_text(error: Exception) -> str:
    """The text to show for a failed open; it never holds picture data."""
    message = getattr(error, "backend_message", None)
    if not isinstance(message, str) or not message:
        message = str(error) or error.__class__.__name__
    if getattr(error, "timed_out", False) and "retry" not in message.casefold():
        return f"{message} No automatic retry was attempted."
    return message


async def _confirm(app: Any, thread_id: str, dialog: ViewOnceConfirmDialog) -> bool:
    """Push the dialog through the app and wait for its answer."""
    decided: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
    dialog.decision = decided

    async def record(result: object) -> None:
        if not decided.done():
            decided.set_result(bool(result))

    await app._push_modal(dialog, thread_id, record)
    # The app refuses the modal when another screen is open or the chat
    # changed; treat that as "no", so nothing is requested.
    if not dialog.is_mounted:
        return False
    return await decided


async def open_view_once(app: Any, thread_id: str, message: Message) -> None:
    """Confirm, request once, and show one view-once photo.

    Runs as an app worker: the request can take as long as a download while
    the app stays usable.  Nothing is requested before the confirmation, and
    at most one request is made, even for repeated keys or a double Enter.
    """
    mode = photo_open_mode(message)
    video = is_view_once_video(message)
    if mode == MODE_OPENED:
        app._set_status(ALREADY_OPENED_TEXT, tone="busy", priority=2, force=True)
        return
    if mode == MODE_BLOCKED:
        app._set_status(
            MESSENGER_ONLY_VIDEO_TEXT if video else MESSENGER_ONLY_TEXT,
            tone="busy",
            priority=2,
            force=True,
        )
        return
    if mode != MODE_AVAILABLE:
        return
    state = state_for(app)
    if state.busy:
        return
    thread_id = str(thread_id)
    message_id = str(message.id)
    replay = is_replay_photo(message)
    state.busy = True
    try:
        dialog = ViewOnceConfirmDialog(
            sender=str(message.sender),
            replay=replay,
            video=video,
            replays_left=state.replays.get((thread_id, message_id)),
        )
        if not await _confirm(app, thread_id, dialog):
            if not app._shutting_down:
                app._set_status(CANCELLED_TEXT, priority=2, force=True)
                app.call_after_refresh(
                    app._restore_action_focus, thread_id, message_id
                )
            return
        if app._shutting_down or app._selected_id != thread_id:
            return
        app._set_status(OPENING_TEXT, tone="busy", priority=1, force=True)
        result = None
        error: Exception | None = None
        try:
            async with app._backend_lock:
                if app._shutting_down:
                    return
                await app._ensure_started_locked()
                result = await app.backend.open_view_once(thread_id, message_id)
        except Exception as exc:  # never retried: the notice may be sent
            error = exc
        if app._shutting_down:
            return
        if error is not None:
            app._set_status(
                error_text(error), tone="error", priority=2, force=True
            )
            return
        if result is None:
            app._set_status(
                COULD_NOT_DISPLAY_TEXT, tone="error", priority=2, force=True
            )
            return

        replays_left = int(result.replays_left)
        state.replays[(thread_id, message_id)] = replays_left
        data = result.image
        mime = result.mime
        result = None

        if mime in _VIDEO_EXT_FOR_MIME:
            if not ffmpeg_available():
                data = None
                await _refresh_after_open(app, thread_id, message_id)
                app._set_status(
                    "View-once video opened, but ffmpeg is required to play it.",
                    tone="error",
                    priority=2,
                    force=True,
                )
                return
            temp_path: Path | None = None
            metadata = None
            try:
                temp_path = await run_off_ui(_write_temp_view_once_video, data, mime)
            except (MediaError, OSError):
                temp_path = None
            finally:
                data = None
            if temp_path is not None:
                try:
                    metadata = await run_off_ui(probe_video_metadata, temp_path)
                except MediaError:
                    metadata = None
            current = next(
                (item for item in app._current_messages if str(item.id) == message_id),
                None,
            )
            if (
                app._shutting_down
                or app._selected_id != thread_id
                or current is None
                or current.unsent
            ):
                _cleanup_temp_video(temp_path)
                if not app._shutting_down:
                    app._set_status(
                        "The view-once video was opened but cannot be shown in this chat.",
                        tone="busy",
                        priority=2,
                        force=True,
                    )
                return
            if temp_path is None or metadata is None:
                _cleanup_temp_video(temp_path)
                await _refresh_after_open(app, thread_id, message_id)
                app._set_status(
                    "The view-once video was opened but could not be displayed.",
                    tone="error",
                    priority=2,
                    force=True,
                )
                return
            if (
                os.name == "nt"
                and not getattr(app, "is_headless", True)
                and not getattr(app, "_kitty_graphics", False)
            ):
                from .win_gdi_player import WinGDIPlayer

                loop = asyncio.get_running_loop()

                def _on_gdi_close(p: Path = temp_path) -> None:
                    try:
                        loop.call_soon_threadsafe(
                            lambda: loop.create_task(
                                _video_viewer_closed(app, thread_id, message_id, p)
                            )
                        )
                    except RuntimeError:
                        _cleanup_temp_video(p)

                if hasattr(app, "_stop_win_gdi_player"):
                    app._stop_win_gdi_player()
                player = WinGDIPlayer(
                    temp_path,
                    metadata,
                    loop=False,
                    start_position=0.0,
                    title_prefix="m-tui (Xem 1 lần — không lưu)",
                    audio_output=getattr(app, "_inline_audio_output", None),
                    audio_available=mpv_available(),
                    on_close=_on_gdi_close,
                )
                app._win_gdi_player = player
                try:
                    player.start()
                except Exception:
                    app._win_gdi_player = None
                    _cleanup_temp_video(temp_path)
                    await _refresh_after_open(app, thread_id, message_id)
                    app._set_status(
                        "The view-once video was opened but could not be displayed.",
                        tone="error",
                        priority=2,
                        force=True,
                    )
                return
            viewer = MediaViewer(
                kind="video",
                item_key=f"view-once:{thread_id}:{message_id}",
                path=temp_path,
                metadata=metadata,
                start_position=0.0,
                start_paused=False,
                audio_output=getattr(app, "_inline_audio_output", None),
                audio_available=mpv_available(),
                kitty=bool(getattr(app, "_kitty_graphics", False)),
                sixel=False,
            )
            await app._push_modal(
                viewer,
                thread_id,
                lambda _res, p=temp_path: _video_viewer_closed(
                    app, thread_id, message_id, p
                ),
            )
            if not viewer.is_mounted:
                _cleanup_temp_video(temp_path)
            return

        try:
            image = await run_off_ui(decode_view_once_image, data, mime)
        except MediaError:
            image = None
        finally:
            data = None  # the bytes live only for this decode

        current = next(
            (item for item in app._current_messages if str(item.id) == message_id),
            None,
        )
        if (
            app._shutting_down
            or app._selected_id != thread_id
            or current is None
            or current.unsent
        ):
            _drop(image)
            if not app._shutting_down:
                app._set_status(
                    COULD_NOT_SHOW_TEXT, tone="busy", priority=2, force=True
                )
            return
        if image is None:
            await _refresh_after_open(app, thread_id, message_id)
            app._set_status(
                COULD_NOT_DISPLAY_TEXT, tone="error", priority=2, force=True
            )
            return

        viewer = ViewOnceViewer(image, replays_left=replays_left, replay=replay)
        await app._push_modal(
            viewer,
            thread_id,
            lambda result: _viewer_closed(app, thread_id, message_id),
        )
        if not viewer.is_mounted:
            viewer.discard()  # the modal was refused; the picture never showed
    finally:
        state.busy = False


def _drop(image: PILImage.Image | None) -> None:
    """Release a decoded picture that will not be shown."""
    if image is None:
        return
    try:
        image.close()
    except Exception:
        pass


async def _viewer_closed(app: Any, thread_id: str, message_id: str) -> None:
    """After the viewer closes: report, then let the chat show the new label."""
    if app._shutting_down:
        return
    app._set_status(CLOSED_TEXT, tone="ok", priority=2, force=True)
    await _refresh_after_open(app, thread_id, message_id)


async def _video_viewer_closed(
    app: Any, thread_id: str, message_id: str, temp_path: Path | None
) -> None:
    """Delete the temporary view-once video after playback stops, then refresh."""
    if temp_path is not None:
        # MediaViewer tears down ffmpeg/mpv off-thread; retry deletion briefly
        # so Windows releases file handles cleanly.
        for delay in (0.0, 0.15, 0.4, 0.8):
            if delay:
                await asyncio.sleep(delay)
            await run_off_ui(_cleanup_temp_video, temp_path)
            if not temp_path.exists():
                break
    if app._shutting_down:
        return
    app._set_status(CLOSED_VIDEO_TEXT, tone="ok", priority=2, force=True)
    await _refresh_after_open(app, thread_id, message_id)


async def _refresh_after_open(app: Any, thread_id: str, message_id: str) -> None:
    """Reload the chat so its label turns into the helper's opened text."""
    if app._shutting_down or app._selected_id != thread_id:
        return
    await app._load_messages(thread_id, preserve_scroll=True)
    app.call_after_refresh(app._restore_action_focus, thread_id, message_id)


__all__ = [
    "ALREADY_OPENED_TEXT",
    "CANCELLED_TEXT",
    "CLOSED_TEXT",
    "CLOSED_VIDEO_TEXT",
    "COULD_NOT_DISPLAY_TEXT",
    "COULD_NOT_SHOW_TEXT",
    "MESSENGER_ONLY_TEXT",
    "MESSENGER_ONLY_VIDEO_TEXT",
    "MODE_AVAILABLE",
    "MODE_BLOCKED",
    "MODE_OPENED",
    "OPENING_TEXT",
    "OTHER_VIEW_ONCE_LABELS",
    "REPLAY_PHOTO_LABEL",
    "REPLAY_PHOTO_OPENED_LABEL",
    "REPLAY_PHOTO_PRESS_LABEL",
    "REPLAY_VIDEO_LABEL",
    "REPLAY_VIDEO_OPENED_LABEL",
    "REPLAY_VIDEO_PRESS_LABEL",
    "VIEW_ONCE_PHOTO_LABEL",
    "VIEW_ONCE_PHOTO_OPENED_LABEL",
    "VIEW_ONCE_PHOTO_PRESS_LABEL",
    "VIEW_ONCE_VIDEO_LABEL",
    "VIEW_ONCE_VIDEO_OPENED_LABEL",
    "VIEW_ONCE_VIDEO_PRESS_LABEL",
    "ViewOnceConfirmDialog",
    "ViewOnceState",
    "decode_view_once_image",
    "display_text",
    "error_text",
    "is_replay_photo",
    "is_view_once_photo",
    "is_view_once_video",
    "open_view_once",
    "photo_open_mode",
    "state_for",
]
