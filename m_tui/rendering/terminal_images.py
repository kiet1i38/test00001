from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from m_tui.ui.widgets.image import ImageWidget

import threading
import weakref
from collections import OrderedDict
from dataclasses import dataclass

from PIL import Image as PILImage
from rich.color import Color as RichColor
from rich.segment import Segment
from rich.style import Style as RichStyle
from textual.app import App
from textual.geometry import Region
from textual.screen import ModalScreen
from textual.strip import Strip
from textual_image.widget import Image as _StockImageWidget
from textual_image.widget.sixel import Image as _SixelImageWidget
from textual_image.widget.sixel import _ImageSixelImpl

from m_tui.media import run_off_ui


def _kitty_graphics_supported() -> bool:
    """True when textual-image detected the kitty graphics protocol."""
    from textual_image.renderable import Image as _AutoRenderable
    from textual_image.renderable.tgp import Image as _TGPRenderable

    return _AutoRenderable is _TGPRenderable


def _sixel_graphics_supported() -> bool:
    """True when textual-image selected the Sixel widget (e.g. Windows Terminal)."""
    return issubclass(_StockImageWidget, _SixelImageWidget)


_HALFCELL_STYLE_CACHE: dict[tuple[int, int, int, int, int, int], RichStyle] = {}


_HALFCELL_STYLE_CACHE_MAX = 4096


def _halfcell_style(tr: int, tg: int, tb: int, br: int, bg: int, bb: int) -> RichStyle:
    key = (tr, tg, tb, br, bg, bb)
    style = _HALFCELL_STYLE_CACHE.get(key)
    if style is not None:
        return style
    if len(_HALFCELL_STYLE_CACHE) >= _HALFCELL_STYLE_CACHE_MAX:
        _HALFCELL_STYLE_CACHE.clear()
    style = RichStyle(
        color=RichColor.from_rgb(tr, tg, tb),
        bgcolor=RichColor.from_rgb(br, bg, bb),
    )
    _HALFCELL_STYLE_CACHE[key] = style
    return style


def _build_halfcell_strips(
    image: PILImage.Image,
    draw_w: int,
    draw_h: int,
    content_w: int,
    bg_style: RichStyle,
) -> list[Strip]:
    """Render a PIL image to cached run-length-merged half-block Strips."""
    rgb = image if image.mode == "RGB" else image.convert("RGB")
    target = (draw_w, draw_h * 2)
    if rgb.size != target:
        rgb = rgb.resize(target, PILImage.Resampling.BILINEAR)
    raw = rgb.tobytes()
    stride = draw_w * 3
    pad_len = max(0, content_w - draw_w)
    pad_seg = Segment(" " * pad_len, bg_style) if pad_len else None
    get_style = _halfcell_style
    strips: list[Strip] = []
    for row in range(draw_h):
        top_base = (row * 2) * stride
        bot_base = top_base + stride
        top_row = raw[top_base : top_base + stride]
        bot_row = raw[bot_base : bot_base + stride]
        segments: list[Segment] = []
        run_key: tuple[int, int, int, int, int, int] | None = None
        run_len = 0
        for col in range(0, stride, 3):
            key = (
                top_row[col] & 0xF8,
                top_row[col + 1] & 0xF8,
                top_row[col + 2] & 0xF8,
                bot_row[col] & 0xF8,
                bot_row[col + 1] & 0xF8,
                bot_row[col + 2] & 0xF8,
            )
            if key == run_key:
                run_len += 1
            else:
                if run_key is not None:
                    segments.append(Segment("▀" * run_len, get_style(*run_key)))
                run_key = key
                run_len = 1
        if run_key is not None:
            segments.append(Segment("▀" * run_len, get_style(*run_key)))
        if pad_seg is not None:
            segments.append(pad_seg)
        strips.append(Strip(segments, max(draw_w, content_w)))
    return strips


_SIXEL_BAND_CACHE_MAX = 48


_SIXEL_BAND_CACHE: OrderedDict[tuple, _SixelBands] = OrderedDict()


_SIXEL_PENDING_WAITERS: dict[tuple, list[weakref.ref]] = {}


_SIXEL_ENCODE_SEM = threading.BoundedSemaphore(2)


@dataclass(frozen=True, slots=True)
class _SixelBands:
    """Pre-encoded, band-independent Sixel stream supporting O(1) vertical crop."""

    width: int
    height: int
    transparent: bool
    palette: str
    bands: tuple[str, ...]

    def slice_rows(self, crop_y: int, crop_bottom: int, cell_h: int) -> str:
        visible_h = (crop_bottom - crop_y) * cell_h
        if visible_h <= 0 or not self.bands:
            return ""
        start_band = max(0, (crop_y * cell_h + 5) // 6) if crop_y > 0 else 0
        max_end_px = min(self.height, start_band * 6 + visible_h)
        if max_end_px <= start_band * 6:
            return ""
        full_bands = max_end_px // 6
        if max_end_px == self.height and (self.height % 6):
            full_bands += 1
        end_band = min(len(self.bands), full_bands)
        if end_band <= start_band:
            return ""
        sliced_h = min(self.height - start_band * 6, (end_band - start_band) * 6)
        p2 = 1 if self.transparent else 0
        return (
            f'\x1bP0;{p2};0q"1;1;{self.width};{sliced_h}'
            + self.palette
            + "".join(self.bands[start_band:end_band])
            + "\x1b\\"
        )


def _encode_sixel_bands(
    image: PILImage.Image,
    pixel_w: int,
    pixel_h: int,
    options: object | None,
    background: tuple[int, int, int, float] | None,
) -> _SixelBands:
    """Encode a PIL image once into independent 6-pixel Sixel bands."""
    from textual_image._sixel import (
        _BAND_HEIGHT,
        _DEFAULT_SIXEL_OPTIONS,
        _HAS_NUMPY,
        MAX_COLORS,
        _compact_palette,
        _compact_palette_np,
        _emit_band,
        _pack_band,
        _PaletteColorTracker,
        _prepare_image,
    )

    with _SIXEL_ENCODE_SEM:
        scaled = image
        if scaled.size != (pixel_w, pixel_h):
            scaled = scaled.resize((pixel_w, pixel_h), PILImage.Resampling.BILINEAR)
        opts = options or _DEFAULT_SIXEL_OPTIONS
        pal_img, alpha_mask = _prepare_image(scaled, opts, background)
        raw_data = pal_img.tobytes()
        if _HAS_NUMPY:
            data, color_registers = _compact_palette_np(pal_img, raw_data, alpha_mask)
        else:
            data, color_registers = _compact_palette(pal_img, raw_data, alpha_mask)
        palette = b"".join(color_registers).decode("ascii")
        width, height = pal_img.size
        band_data = [bytearray(width) for _ in range(MAX_COLORS)]
        zero_fill = bytes(width)
        allow_fill = alpha_mask is None
        encoded_bands: list[str] = []
        for band_y in range(0, height, _BAND_HEIGHT):
            band_h = min(_BAND_HEIGHT, height - band_y)
            spans = _pack_band(data, band_y, band_h, width, band_data, alpha_mask)
            chunk = _emit_band(
                spans, band_data, _PaletteColorTracker(), band_h, allow_fill=allow_fill
            )
            encoded_bands.append(bytes(chunk).decode("ascii"))
            for c in spans:
                band_data[c][:] = zero_fill
        return _SixelBands(
            width=width,
            height=height,
            transparent=alpha_mask is not None,
            palette=palette,
            bands=tuple(encoded_bands),
        )


def _store_sixel_bands(cache_key: tuple, bands: _SixelBands) -> None:
    _SIXEL_BAND_CACHE[cache_key] = bands
    _SIXEL_BAND_CACHE.move_to_end(cache_key)
    while len(_SIXEL_BAND_CACHE) > _SIXEL_BAND_CACHE_MAX:
        _SIXEL_BAND_CACHE.popitem(last=False)


class _FastSixelImpl(_ImageSixelImpl):
    """Sixel renderer with O(1) band-sliced crop, async encode, and 60fps scroll."""

    DEFAULT_CSS = """
    _FastSixelImpl {
        width: 100%;
        height: 100%;
    }
    """

    def __init__(self, image=None, sixel_options=None) -> None:
        super().__init__(image=image, sixel_options=sixel_options)
        self._halfcell_cache: tuple[tuple, list[Strip]] | None = None

    def _render_halfcell_crop(self, crop: Region, terminal_sizes) -> list[Strip]:
        image = self.image
        content_w, content_h = self.content_size
        clear_style = self._get_clear_style()
        if not isinstance(image, PILImage.Image) or content_w <= 0 or content_h <= 0:
            blank = Strip.blank(max(0, crop.width), clear_style)
            return [blank for _ in range(max(0, crop.height))]
        from textual_image._geometry import ImageSize

        parent = self.parent
        styled_w, styled_h = (
            parent._get_styled_size() if hasattr(parent, "_get_styled_size") else ("auto", "auto")
        )
        draw_w, draw_h = ImageSize(
            image.width, image.height, width=styled_w, height=styled_h
        ).get_cell_size(content_w, content_h, terminal_sizes)
        if draw_w <= 0 or draw_h <= 0:
            blank = Strip.blank(max(0, crop.width), clear_style)
            return [blank for _ in range(max(0, crop.height))]
        hc_key = (
            id(image),
            image.size,
            draw_w,
            draw_h,
            content_w,
            terminal_sizes.width,
            terminal_sizes.height,
        )
        cached = self._halfcell_cache
        if cached is not None and cached[0] == hc_key:
            strips = cached[1]
        else:
            strips = _build_halfcell_strips(image, draw_w, draw_h, content_w, clear_style)
            self._halfcell_cache = (hc_key, strips)
        blank = Strip.blank(crop.width, clear_style)
        full_width = crop.x == 0 and crop.width == content_w
        out: list[Strip] = []
        for y in range(crop.y, crop.bottom):
            if 0 <= y < len(strips):
                strip = strips[y]
                if not full_width:
                    strip = strip.crop(crop.x, crop.right)
                out.append(strip)
            else:
                out.append(blank)
        return out

    def _schedule_sixel_encode(
        self,
        cache_key: tuple,
        image: PILImage.Image,
        pixel_w: int,
        pixel_h: int,
        background: tuple[int, int, int, float],
    ) -> None:
        waiters = _SIXEL_PENDING_WAITERS.get(cache_key)
        if waiters is not None:
            waiters.append(weakref.ref(self))
            return
        _SIXEL_PENDING_WAITERS[cache_key] = [weakref.ref(self)]
        options = self._sixel_options

        async def _encode_worker() -> None:
            try:
                bands = await run_off_ui(
                    _encode_sixel_bands, image, pixel_w, pixel_h, options, background
                )
                _store_sixel_bands(cache_key, bands)
            except Exception:
                return
            finally:
                pending = _SIXEL_PENDING_WAITERS.pop(cache_key, [])
            for ref in pending:
                target = ref()
                if target is not None and target.is_mounted:
                    target.refresh(layout=False)

        try:
            self.app.run_worker(
                _encode_worker(),
                name="m-tui-sixel-encode",
                exclusive=False,
                exit_on_error=False,
            )
        except Exception:
            _SIXEL_PENDING_WAITERS.pop(cache_key, None)

    def render_lines(self, crop: Region) -> list[Strip]:
        from textual.dom import NoScreen

        try:
            if not self.image or not self.screen.is_active:
                return []
        except NoScreen:
            return []
        image = self.image
        if not isinstance(image, PILImage.Image):
            return super().render_lines(crop)
        from textual_image._geometry import ImageSize
        from textual_image._terminal import get_cell_size

        terminal_sizes = get_cell_size()
        is_modal = isinstance(self.screen, ModalScreen)
        if not is_modal and getattr(self.app, "_sixel_fast_scroll", False):
            return self._render_halfcell_crop(crop, terminal_sizes)

        content_w, content_h = self.content_size
        if content_w <= 0 or content_h <= 0:
            return []
        parent = self.parent
        styled_w, styled_h = (
            parent._get_styled_size() if hasattr(parent, "_get_styled_size") else ("auto", "auto")
        )
        image_size = ImageSize(image.width, image.height, width=styled_w, height=styled_h)
        pixel_w, pixel_h = image_size.get_pixel_size(content_w, content_h, terminal_sizes)
        if pixel_w <= 0 or pixel_h <= 0:
            return []
        background = self._get_background_rgba()
        has_alpha = image.mode in ("RGBA", "LA", "PA")
        cache_key = (
            id(image),
            image.size,
            pixel_w,
            pixel_h,
            self._sixel_options,
            background if has_alpha else None,
        )
        bands = _SIXEL_BAND_CACHE.get(cache_key)
        if bands is None:
            self._schedule_sixel_encode(cache_key, image, pixel_w, pixel_h, background)
            return self._render_halfcell_crop(crop, terminal_sizes)
        _SIXEL_BAND_CACHE.move_to_end(cache_key)
        # Full-width vertical slice uses O(1) pre-encoded band concatenation.
        if crop.x == 0 and crop.width == content_w:
            sixel_data = bands.slice_rows(crop.y, crop.bottom, max(1, terminal_sizes.height))
            clear_style = self._get_clear_style()
            clear_segment = Segment(" " * crop.width, style=clear_style)
            if not sixel_data or crop.height <= 0:
                return [
                    Strip([clear_segment], cell_length=crop.width)
                    for _ in range(max(0, crop.height))
                ]
            sixel_segments = self._get_sixel_segments(sixel_data)
            lines = [Strip([clear_segment], cell_length=crop.width) for _ in range(crop.height - 1)]
            lines.append(Strip([clear_segment, *sixel_segments], cell_length=crop.width))
            return lines
        return super().render_lines(crop)


def _safe_tgp_delete(image_id: int) -> str:
    from textual_image._terminal import prepare_terminal_sequence

    return prepare_terminal_sequence(f"\x1b_Ga=d,d=I,i={image_id},q=2\x1b\\")


def _install_safe_tgp_cleanup(renderable: object, app: App[None]) -> None:
    """Replace textual-image's ambiguous delete with id-scoped deletion."""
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
            # Before Textual owns a driver, retain textual-image's output
            # path but with the corrected, id-scoped delete arguments.
            from textual_image.renderable.tgp import _send_tgp_message

            _send_tgp_message(a="d", d="I", i=int(image_id), q=2)
        renderable.terminal_image_id = None

    renderable.cleanup = cleanup  # type: ignore[attr-defined]
    renderable._m_tui_safe_cleanup = True  # type: ignore[attr-defined]


def _cleanup_image_widget(widget: ImageWidget | None) -> None:
    if widget is None:
        return
    renderable = getattr(widget, "_renderable", None)
    if renderable is not None:
        try:
            renderable.cleanup()
        except Exception:
            pass
