"""Full-screen viewer for one opened view-once photo.

``ViewOnceViewer`` is a :class:`ModalScreen` that fills the terminal with one
picture and a one-row footer.  The picture is a plain in-memory
``PIL.Image``: it is never written to the media cache, a thumbnail LRU, or a
temporary file, and it is dropped as soon as the screen closes.

Display goes through :class:`m_tui.app.ImageWidget`, so the picture is scaled
and encoded off the UI thread by the same code the chat uses, and a Kitty/
TGP terminal receives the pixels inline in the escape sequence itself
(textual-image 0.14.4 sends ``f=100`` chunks and never a temp file).  Closing
deletes the terminal image id first, exactly like the media viewer, then
clears every reference to the decoded picture.

Esc, ``q``, ``o``, Enter and a click outside the picture all close it.  There
is no save, copy, zoom export, or external viewer.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PIL import Image as PILImage
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import ModalScreen
from textual.widgets import Static

if TYPE_CHECKING:
    from .ui.widgets.image import ImageWidget

FOOTER_TEXT = "View-once photo | not saved | Esc close"
HINT_COLOR = "#86aeb2"


class ViewOnceViewer(ModalScreen[None]):
    """One view-once picture as large as the terminal allows.

    Parameters
    ----------
    image:
        The decoded picture.  Ownership passes to the screen; it is closed
        and dropped when the screen closes.
    replays_left:
        Openings the helper says remain after this one (0 for a single view).
    replay:
        True for a replay photo, which shows how many views are left.
    cell_pixel_size:
        ``(width, height)`` of one terminal cell in pixels; None auto-detects
        via textual-image (inject it in tests for determinism).
    """

    CSS = """
    ViewOnceViewer {
        align: center middle;
        background: #071418;
    }
    ViewOnceViewer #view-once-footer {
        dock: bottom;
        height: 1;
        color: #86aeb2;
        text-align: center;
    }
    """

    BINDINGS = [
        Binding("escape", "close", "Close", show=False),
        Binding("q", "close", "Close", show=False),
        Binding("o", "close", "Close", show=False),
        Binding("enter", "close", "Close", show=False),
    ]

    def __init__(
        self,
        image: PILImage.Image | None,
        *,
        replays_left: int = 0,
        replay: bool = False,
        cell_pixel_size: tuple[int, int] | None = None,
    ) -> None:
        super().__init__()
        self._image = image
        self._replays_left = max(0, int(replays_left))
        self._replay = bool(replay)
        self._image_widget: ImageWidget | None = None
        self._footer: Static | None = None
        # Named _close_started, never _closed: Textual's MessagePump owns a
        # _closed flag and shadowing it stops the screen from ever being
        # removed (the whole app pump then stalls).
        self._close_started = False
        # The press that opened this screen may deliver its MouseUp/Click
        # afterwards; those must neither close it nor be mistaken for one.
        self._swallow_until_press = True
        if cell_pixel_size is None:
            from textual_image._terminal import get_cell_size

            try:
                cell = get_cell_size()
                cell_pixel_size = (max(1, cell.width), max(1, cell.height))
            except Exception:
                cell_pixel_size = (10, 20)
        self._cell_px = (
            max(1, int(cell_pixel_size[0])),
            max(1, int(cell_pixel_size[1])),
        )

    # -- composition ----------------------------------------------------

    def compose(self) -> ComposeResult:
        self._footer = Static("", id="view-once-footer", markup=False)
        yield self._footer

    def on_mount(self) -> None:
        self._mount_image()
        self._update_footer()

    def _mount_image(self) -> None:
        from .ui.widgets.image import ImageWidget  # local import: app imports this module

        image = self._image
        if image is None:
            return
        width, height = self._fitted_cells()
        widget = ImageWidget(image, placeholder_text="")
        widget.styles.width = width
        widget.styles.height = height
        # Mounted on the screen itself, which centres it; the footer is docked.
        self.mount(widget)
        self._image_widget = widget

    def on_resize(self, event: events.Resize) -> None:
        if self._close_started or self._image is None:
            return
        widget = self._image_widget
        if widget is None:
            return
        width, height = self._fitted_cells()
        widget.styles.width = width
        widget.styles.height = height
        self._update_footer()

    def _fitted_cells(self) -> tuple[int, int]:
        """Largest cell box that keeps the picture's aspect in this screen."""
        screen_w = max(1, self.size.width)
        screen_h = max(1, self.size.height)
        avail_w = max(1, screen_w - 2)
        avail_h = max(1, screen_h - 1)  # the footer row
        image = self._image
        if image is None or image.width <= 0 or image.height <= 0:
            return 1, 1
        cell_w, cell_h = self._cell_px
        # Cells wide per cell tall for square pixels.
        cell_aspect = (image.width * cell_h) / (image.height * cell_w)
        width = avail_w
        height = max(1, round(width / cell_aspect))
        if height > avail_h:
            height = avail_h
            width = max(1, round(height * cell_aspect))
        return max(1, min(width, avail_w)), max(1, min(height, avail_h))

    # -- footer ---------------------------------------------------------

    def footer_text(self) -> str:
        """The one footer row: what this is, that it is not saved, how to close."""
        if not self._replay:
            return FOOTER_TEXT
        if self._replays_left > 1:
            return f"{FOOTER_TEXT} | {self._replays_left} more views left"
        if self._replays_left == 1:
            return f"{FOOTER_TEXT} | 1 more view left"
        return f"{FOOTER_TEXT} | last view"

    def _update_footer(self) -> None:
        footer = self._footer
        if footer is None:
            return
        text = self.footer_text()
        width = max(1, self.size.width)
        if len(text) > width:
            text = text[: max(1, width - 1)] + "…"
        footer.update(Text(text, style=HINT_COLOR), layout=False)

    # -- mouse ----------------------------------------------------------

    def on_mouse_down(self, event: events.MouseDown) -> None:
        # The first press that reaches the screen ends the opening-gesture
        # guard; every later click is treated as a real one.
        self._swallow_until_press = False

    def on_mouse_up(self, event: events.MouseUp) -> None:
        if self._swallow_until_press:
            event.stop()

    def on_click(self, event: events.Click) -> None:
        # A click on the picture keeps it open; anything else closes it.  The
        # hit test is done here rather than by stopping the event in a wrapper
        # widget, so it does not depend on where the click was dispatched.
        event.stop()
        if self._swallow_until_press:
            return
        if self._click_inside_picture(event.x, event.y):
            return
        self._close()

    def _click_inside_picture(self, x: int, y: int) -> bool:
        widget = self._image_widget
        if widget is None:
            return False
        region = widget.region
        return (
            region.x <= x < region.right
            and region.y <= y < region.bottom
        )

    # -- closing --------------------------------------------------------

    def action_close(self) -> None:
        self._close()

    def _close(self) -> None:
        if self._close_started:
            return
        self._close_started = True
        self.discard()
        self.dismiss(None)

    def discard(self) -> None:
        """Delete the terminal image and drop every picture reference."""
        widget = self._image_widget
        self._image_widget = None
        image = self._image
        self._image = None
        if widget is not None:
            from .rendering.terminal_images import _cleanup_image_widget  # local: app imports this

            worker = getattr(widget, "_prepare_worker", None)
            widget._prepare_worker = None
            widget._prepare_inflight_key = None
            if worker is not None:
                try:
                    worker.cancel()
                except Exception:
                    pass
            try:
                _cleanup_image_widget(widget)
            except Exception:
                pass
            widget._image = None
            widget._renderable = None
        if image is not None:
            try:
                image.close()
            except Exception:
                pass

    def on_unmount(self) -> None:
        # Closing normally already ran discard(); this covers app exit with
        # the viewer still open.
        self.discard()


__all__ = ["FOOTER_TEXT", "ViewOnceViewer"]
