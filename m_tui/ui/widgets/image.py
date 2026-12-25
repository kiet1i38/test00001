from __future__ import annotations

from PIL import Image as PILImage
from rich.text import Text
from textual.app import ComposeResult
from textual.widgets import Static
from textual_image.widget import Image as _StockImageWidget

from m_tui.rendering.terminal_images import (
    _cleanup_image_widget,
    _FastSixelImpl,
    _install_safe_tgp_cleanup,
    _sixel_graphics_supported,
)


class ImageWidget(_StockImageWidget, Static, Renderable=_StockImageWidget._Renderable):
    """A fixed-geometry media slot with off-thread renderer preparation.

    It is also a ``Static`` so loading/error text keeps the existing text
    APIs. A mounted slot can change between placeholder and pixels without
    recompose, mount, unmount, or layout. TGP renderables are reused while
    their image and cell box stay unchanged, so scrolling does not retransmit.
    """

    _error_text = "Image could not be displayed."

    def __init__(
        self,
        image=None,
        *,
        placeholder_text: str = "",
        **kwargs,
    ) -> None:
        super().__init__(image, **kwargs)
        self._placeholder_text = placeholder_text
        self._prepared_key: tuple | None = None
        self._prepare_token = 0
        self._prepare_worker: object | None = None
        self._prepare_inflight_key: tuple | None = None
        self._sixel_impl: _FastSixelImpl | None = None
        Static.update(
            self,
            Text(placeholder_text, style="#86aeb2"),
            layout=False,
        )

    def compose(self) -> ComposeResult:
        if _sixel_graphics_supported():
            impl = _FastSixelImpl(self._image, getattr(self, "_sixel_options", None))
            impl.display = self._image is not None
            self._sixel_impl = impl
            yield impl

    def _request_preparation(self) -> None:
        if _sixel_graphics_supported():
            return
        if self._image is None or not self.is_attached:
            return
        handler = getattr(self.app, "_prepare_image_widget", None)
        if handler is not None:
            handler(self)

    def set_media(self, image, *, placeholder_text: str = "") -> None:
        """Replace slot content in place, preserving its exact cell box."""
        self._prepare_token += 1
        worker = self._prepare_worker
        if worker is not None:
            worker.cancel()
        self._prepare_worker = None
        self._prepare_inflight_key = None
        self._prepared_key = None
        _cleanup_image_widget(self)
        self._renderable = None
        self._placeholder_text = placeholder_text
        self._image = image
        if image is None:
            self._image_width = 0
            self._image_height = 0
        elif isinstance(image, PILImage.Image):
            self._image_width, self._image_height = image.size
        else:
            raise TypeError("in-place media updates require a PIL image or None")
        Static.update(
            self,
            Text(placeholder_text, style="#86aeb2"),
            layout=False,
        )
        if _sixel_graphics_supported():
            impl = self._sixel_impl
            if impl is not None:
                impl.image = image
                impl.display = image is not None
                impl.refresh(layout=False)
            self.refresh(layout=False)
            return
        self._request_preparation()

    def set_placeholder_text(self, text: str) -> None:
        self._placeholder_text = text
        Static.update(self, Text(text, style="#86aeb2"), layout=False)

    def reset_transmission(self) -> None:
        """Force a fresh terminal payload after the terminal was cleared."""
        self._prepare_token += 1
        self._prepared_key = None
        self._prepare_inflight_key = None
        _cleanup_image_widget(self)
        self._renderable = None
        if _sixel_graphics_supported():
            impl = self._sixel_impl
            if impl is not None and impl.is_mounted:
                impl.refresh(layout=False)
            self.refresh(layout=False)
            return
        self.refresh(layout=False)
        self._request_preparation()

    def _preparation_cell_size(self) -> tuple[int, int] | None:
        styled_w, styled_h = self._get_styled_size()

        def dimension(styled, scalar, fallback: int) -> int:
            if isinstance(styled, int) and styled > 0:
                return styled
            if scalar is not None and scalar.is_cells and scalar.value > 0:
                return int(scalar.value)
            return fallback

        size = self.content_size
        if size.width <= 0 or size.height <= 0:
            size = self.region.size
        width = dimension(styled_w, self.styles.width, size.width)
        height = dimension(styled_h, self.styles.height, size.height)
        if width <= 0 or height <= 0:
            return None
        return width, height

    def _preparation_key(self, cell_size: tuple[int, int]) -> tuple | None:
        image = self._image
        if not isinstance(image, PILImage.Image):
            return None
        from textual_image._terminal import get_cell_size

        cell = get_cell_size()
        return (
            id(image),
            image.size,
            image.mode,
            cell_size,
            (cell.width, cell.height),
            self._Renderable,
        )

    def render(self):
        if self._image is None:
            return Text(self._placeholder_text, style="#86aeb2")
        renderable = self._renderable
        if renderable is None:
            # Standalone use outside MessengerApp retains textual-image's
            # normal behavior. The app always prepares before this path.
            try:
                handler = getattr(self.app, "_prepare_image_widget", None)
            except Exception:
                handler = None
            if handler is not None:
                return Text(self._placeholder_text, style="#86aeb2")
            renderable = self._Renderable(self._image, "auto", "auto")
            self._renderable = renderable
        try:
            _install_safe_tgp_cleanup(renderable, self.app)
        except Exception:
            pass
        return renderable

    def on_mount(self) -> None:
        self._request_preparation()

    def on_resize(self) -> None:
        self._request_preparation()

    def on_unmount(self) -> None:
        self._prepare_token += 1
        worker = self._prepare_worker
        if worker is not None:
            worker.cancel()
        self._prepare_worker = None
        self._prepare_inflight_key = None
        _cleanup_image_widget(self)


ImageWidget._css_type_names = ImageWidget._css_type_names | Static._css_type_names
