"""Responsive Textual messenger interface."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import os
import subprocess
import threading
import time
import weakref
from collections.abc import Awaitable, Callable
from pathlib import Path

from rich.color import Color as RichColor
from rich.segment import Segment
from rich.style import Style as RichStyle
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.geometry import Offset, Region, Size
from textual.reactive import Reactive
from textual.screen import ModalScreen
from textual.strip import Strip
from textual.timer import Timer
from textual.widgets import Input, Label, ListItem, ListView, Static

from textual_image.widget import Image as _StockImageWidget
from textual_image.widget.sixel import (
    Image as _SixelImageWidget,
    _ImageSixelImpl,
)
from PIL import Image as PILImage

from .actions import (
    ConfirmUnsendDialog,
    EmojiPicker,
    PinDialog,
    TransferDialog,
    display_path,
    downloads_folder,
    next_free_path,
)
from . import gc_tune
from . import meta_ai
from . import view_once as view_once_flow
from .attachment_rows import (
    audio_label,
    audio_row_text,
    caption_attachment_name,
    file_row_text,
    format_size,
    preview_text,
    safe_file_suggestion,
)
from .audio_player import AudioPlayer
from .clipboard import (
    cleanup_stale_temp_dirs,
    is_windows_ctrl_v_pressed,
    is_windows_terminal_foreground,
    parse_pasted_file_paths,
    read_clipboard,
    windows_clipboard_has_image,
    windows_clipboard_has_non_text_media,
)
from .inline_video import InlineVideoController, InlineVideoWidget
from .media_viewer import MediaViewer, MediaViewerResult
from .seek_bar import PauseToggled, SeekBar, SeekRequested
from .staging import (
    StagedAttachment,
    StagingStore,
    StagingStrip,
    is_unconfirmed_send_error,
    load_thumbnail_image,
    next_view_once_mode,
)
from .message_times import (
    MessageTiming,
    local_time_text,
    message_timings,
    sender_line,
)
from .message_window import (
    WindowSlice,
    grow_window,
    reconcile_window,
    trim_window,
    units_for_window,
)
from .media_group import (
    TILE_DEFAULT_WIDTH,
    TILE_HEIGHT,
    TILE_PADDING,
    MediaGroup,
    TileSpec,
    _is_generated_caption,
    compute_media_groups,
    group_counter_text,
)
from .media_size import (
    SINGLE_MEDIA_MAX_HEIGHT,
    UNKNOWN_MEDIA_PIXEL_SIZE,
    media_cell_box,
)
from .reply_text import is_messenger_label, quote_text, reply_quote_rows
from .reply_thumb import (
    REPLY_THUMB_MAX_HEIGHT,
    REPLY_THUMB_MAX_WIDTH,
    REPLY_THUMB_PAIR_WIDTH,
    ReplyThumbHost,
    ReplyThumbItem,
    ReplyThumbSpec,
)
from .media_render import (
    PreparedImage,
    PreparedSegmentRenderable,
    PreparedTGPRenderable,
    allocate_tgp_image_id,
    is_tgp_renderable,
    prepare_image_renderable,
)
from .media import (
    MAX_AUTO_DOWNLOAD_BYTES,
    MAX_DECODED_IMAGE_BYTES,
    MediaError,
    MediaSizeCache,
    build_mpv_args,
    delete_cached_media,
    detect_media_kind,
    extract_poster_frame,
    ffmpeg_available,
    format_duration,
    inline_image_max_px,
    INLINE_IMAGE_HEADROOM,
    load_display_image,
    malloc_trim,
    media_cache_dir,
    media_cache_key,
    media_cache_path,
    mpv_available,
    poster_cache_path,
    probe_video_duration,
    probe_video_metadata,
    read_display_pixel_size,
    run_off_ui,
    store_in_cache,
    write_mpv_input_conf,
)
from .models import (
    Backend,
    Conversation,
    HistoryResult,
    Message,
    ReplyTo,
    RestoreResult,
)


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


def _halfcell_style(
    tr: int, tg: int, tb: int, br: int, bg: int, bb: int
) -> RichStyle:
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
        _PaletteColorTracker,
        _compact_palette,
        _compact_palette_np,
        _emit_band,
        _pack_band,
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
            parent._get_styled_size()
            if hasattr(parent, "_get_styled_size")
            else ("auto", "auto")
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
            strips = _build_halfcell_strips(
                image, draw_w, draw_h, content_w, clear_style
            )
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
            parent._get_styled_size()
            if hasattr(parent, "_get_styled_size")
            else ("auto", "auto")
        )
        image_size = ImageSize(
            image.width, image.height, width=styled_w, height=styled_h
        )
        pixel_w, pixel_h = image_size.get_pixel_size(
            content_w, content_h, terminal_sizes
        )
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
            self._schedule_sixel_encode(
                cache_key, image, pixel_w, pixel_h, background
            )
            return self._render_halfcell_crop(crop, terminal_sizes)
        _SIXEL_BAND_CACHE.move_to_end(cache_key)
        # Full-width vertical slice uses O(1) pre-encoded band concatenation.
        if crop.x == 0 and crop.width == content_w:
            sixel_data = bands.slice_rows(
                crop.y, crop.bottom, max(1, terminal_sizes.height)
            )
            clear_style = self._get_clear_style()
            clear_segment = Segment(" " * crop.width, style=clear_style)
            if not sixel_data or crop.height <= 0:
                return [
                    Strip([clear_segment], cell_length=crop.width)
                    for _ in range(max(0, crop.height))
                ]
            sixel_segments = self._get_sixel_segments(sixel_data)
            lines = [
                Strip([clear_segment], cell_length=crop.width)
                for _ in range(crop.height - 1)
            ]
            lines.append(
                Strip([clear_segment, *sixel_segments], cell_length=crop.width)
            )
            return lines
        return super().render_lines(crop)


def _safe_tgp_delete(image_id: int) -> str:
    from textual_image._terminal import prepare_terminal_sequence

    return prepare_terminal_sequence(
        f"\x1b_Ga=d,d=I,i={image_id},q=2\x1b\\"
    )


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
            impl = _FastSixelImpl(
                self._image, getattr(self, "_sixel_options", None)
            )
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


# Textual follows only the first base when collecting CSS type names. Keep
# both public widget identities so existing query(Static) callers can see the
# placeholder text as well as query(Image) callers seeing the media slot.
ImageWidget._css_type_names = ImageWidget._css_type_names | Static._css_type_names


# Single base characters that have an emoji variation sequence (U+FE0F) but
# default to text presentation. Messenger sometimes sends these without the
# variation selector, causing terminals to render them as monochrome text
# with mismatched measured/drawn widths. For DISPLAY ONLY, we append U+FE0F.
_TEXT_PRESENTATION_DEFAULTS = frozenset(
    "❤☺☹✌☝✏☠♥✔☀⚡✈☎⏰⌚⌛⎈➰➿⬛⬜"
)


def _display_emoji(emoji: str) -> str:
    """Normalize an emoji for display by appending U+FE0F where needed.

    Only affects single base characters that default to text presentation.
    Sequences already containing FE0F, ZWJ, skin tones, flags, or keycaps
    are left unchanged. The model value is never modified.
    """
    if len(emoji) != 1:
        return emoji
    if emoji in _TEXT_PRESENTATION_DEFAULTS:
        return emoji + "\ufe0f"
    return emoji


# Generated attachment caption prefixes live in media_group (shared with the
# grouping logic); _is_generated_caption is re-exported here for callers.


def _kind_label(kind: str, detected: str = "") -> str:
    """Human-readable label for an attachment kind."""
    if detected == "gif" or kind == "gif":
        return "GIF"
    if kind == "video" or detected == "video":
        return "Video"
    if kind == "image" or detected == "image":
        return "Photo"
    return "Attachment"


_MAX_MEDIA_DOWNLOAD_ATTEMPTS = 3
_MEDIA_WORK_WINDOW = 36
_UNKNOWN_ATTACHMENT_ERROR = "unknown attachment for this conversation"


def _join_pasted_lines(text: str) -> tuple[str, int]:
    """Fold pasted text into one composer line.

    Returns the joined text and how many non-blank lines it came from.
    The composer is a single-line field, so dropping lines would silently
    lose text: each line is trimmed, blank lines are skipped, and the rest
    are joined with one space.
    """
    lines = [line.strip() for line in text.splitlines()]
    kept = [line for line in lines if line]
    return " ".join(kept), len(kept)


def _shrink_image(image: PILImage.Image, box: tuple[int, int]) -> PILImage.Image:
    """A copy of ``image`` at most ``box`` pixels; the source is untouched."""
    small = image.copy()
    small.thumbnail((max(1, box[0]), max(1, box[1])))
    return small


def _is_unknown_attachment_error(error: Exception) -> bool:
    return _UNKNOWN_ATTACHMENT_ERROR in str(error).casefold()


def _download_path_taken(error: Exception, path: Path) -> bool:
    if isinstance(error, FileExistsError):
        return True
    reason = str(error).casefold()
    return os.path.lexists(path) and ("exist" in reason or "eexist" in reason)


# Own sent view-once items.  The helper reports them as label rows too, but the
# media never reached this app: the recipient's copy is the only one.
_SENT_VIEW_ONCE_NOUNS = {
    "[View-once photo sent]": "view-once photo",
    "[View-once photo sent: opened]": "view-once photo",
    "[View-once video sent]": "view-once video",
    "[View-once video sent: opened]": "view-once video",
    "[Replay photo sent]": "replay photo",
    "[Replay photo sent: opened]": "replay photo",
    "[Replay video sent]": "replay video",
    "[Replay video sent: opened]": "replay video",
}


def _sent_view_once_text(message: Message) -> str:
    """Why an own sent view-once row cannot be opened or saved here."""
    if not message.from_me:
        return ""
    noun = _SENT_VIEW_ONCE_NOUNS.get(str(message.text), "")
    if not noun:
        return ""
    return (
        f"You sent this {noun}, so it is recipient-only: there is nothing here "
        "to open or save. Use your original file instead."
    )


class InboxListView(ListView):
    """ListView whose positional index can be changed without emitting events."""

    _highlight_suspensions = 0

    def watch_index(self, old_index: int | None, new_index: int | None) -> None:
        if self._highlight_suspensions:
            return
        super().watch_index(old_index, new_index)


class ConversationItem(ListItem):
    """One inbox row which draws its title and preview itself."""

    def __init__(self, conversation: Conversation) -> None:
        self.conversation_id = str(conversation.id)
        self._title = str(conversation.title)
        self._preview = preview_text(str(conversation.preview))
        super().__init__(markup=False)

    @property
    def title_text(self) -> str:
        return self._title

    @property
    def preview_text(self) -> str:
        return self._preview

    def update_conversation(self, conversation: Conversation) -> bool:
        """Update changed text without replacing the row or requesting layout."""
        conversation_id = str(conversation.id)
        title = str(conversation.title)
        preview = preview_text(str(conversation.preview))
        if (
            conversation_id == self.conversation_id
            and title == self._title
            and preview == self._preview
        ):
            return False
        self.conversation_id = conversation_id
        self._title = title
        self._preview = preview
        self.refresh(layout=False)
        return True

    def render(self) -> Text:
        text = Text(end="", no_wrap=True, overflow="ellipsis")
        text.append(self._title, style="bold")
        text.append("\n")
        text.append(self._preview, style="#86aeb2")
        return text


class MessageWidget(Vertical, ReplyThumbHost):
    """A single message row: reply quote, sender+text, media, reactions.

    Widgets are keyed by (message_id, attachment_id, occurrence) so albums
    (multiple attachments sharing one message id) each get their own widget.
    """

    def __init__(
        self,
        message: Message,
        *,
        widget_key: tuple[str, str, int],
        selected: bool,
        album_index: int = 0,
        album_size: int = 1,
        media_text: str | None = None,
        media_image: object | None = None,
        media_kind: str = "",
        media_cell_size: tuple[int, int] | None = None,
        tile_mode: bool = False,
        reply_thumb: ReplyThumbSpec | None = None,
        reply_text: str | None = None,
        timing: MessageTiming | None = None,
    ) -> None:
        super().__init__(classes="message-widget")
        self.message = message
        self.widget_key = widget_key
        self.message_id = widget_key[0]
        self.attachment_id = widget_key[1]
        self._selected = selected
        self._album_index = album_index
        self._album_size = album_size
        self._timing = MessageTiming() if timing is None else timing
        self._media_text = media_text
        self._media_image = media_image
        self._media_kind = media_kind
        self._media_cell_size = media_cell_size
        self._tile_mode = tile_mode
        self._image_widget: ImageWidget | None = None
        self._inline_widget: InlineVideoWidget | None = None
        self._hint_widget: Static | None = None
        self._seek_bar: SeekBar | None = None
        self._media_placeholder: ImageWidget | None = None
        # Tiles never show a reply quote, so they never get a thumbnail.
        self._reply_thumb = None if tile_mode else reply_thumb
        self._reply_thumb_strip = None
        self._reply_text = reply_text
        if tile_mode:
            self.add_class("-tile")
            self.set_class(selected, "-tile-selected")
        else:
            self.set_class(selected, "-selected")
            self.set_class(not self._timing.show_sender, "-continuation")
        if album_size > 1:
            self.set_class(True, "-album")

    def _size_updated(
        self,
        size: Size,
        virtual_size: Size,
        container_size: Size,
        layout: bool = True,
    ) -> bool:
        """Ignore reflows which leave this message's geometry unchanged."""
        if (
            size == self._size
            and virtual_size == self.virtual_size
            and container_size == self._container_size
        ):
            return False
        return super()._size_updated(size, virtual_size, container_size, layout)

    def _quote_text(self) -> str:
        """The quote text to show: the app's ready text, else a local fallback."""
        if self._reply_text is not None:
            return self._reply_text
        reply_to = self.message.reply_to
        if reply_to is None:
            return ""
        sender = str(reply_to.sender)
        rows = reply_quote_rows(str(reply_to.text), sender=sender)
        return quote_text("Reply to", sender, rows)

    def set_reply_quote(self, text: str) -> None:
        """Show the current quote text, updating the row only when different.

        The quote can change while the message itself does not: the quoted
        target loads later, or is unsent later.  Separate from update() so
        the early return there still refreshes it.
        """
        self._reply_text = text
        for child in self.children:
            if not child.has_class("reply-quote"):
                continue
            content = child.content
            current = content.plain if hasattr(content, "plain") else str(content)
            if current != text:
                child.update(Text(text, style="#86aeb2"))
            return

    def on_mount(self) -> None:
        handler = getattr(self.app, "_gc_note_widget_churn", None)
        if handler is not None:
            handler(1)
        sync_seek = getattr(self.app, "_sync_message_seek_bar", None)
        if sync_seek is not None:
            sync_seek(self)

    def on_unmount(self) -> None:
        handler = getattr(self.app, "_gc_note_widget_churn", None)
        if handler is not None:
            handler(1)

    def compose(self) -> ComposeResult:
        if self._tile_mode:
            yield from self._compose_tile()
            return
        message = self.message
        self._hint_widget = None
        self._seek_bar = None
        self._image_widget = None
        self._media_placeholder = None
        # Recomposing must not blank the pictures of a visible row.
        previous_strip = self._reply_thumb_strip
        self._reply_thumb_strip = None
        if self._timing.date_separator:
            yield self._date_separator_row()
        if message.reply_to is not None:
            yield Static(
                Text(self._quote_text(), style="#86aeb2"),
                classes="reply-quote", markup=False,
            )
            if self._reply_thumb is not None:
                strip = self._build_reply_thumb_strip()
                if previous_strip is not None:
                    strip.set_images(previous_strip._images)
                yield strip
        yield Static(self._line_text(message), classes="message-line", markup=False)
        if (
            self._media_image is not None
            or self._inline_widget is not None
            or self._media_cell_size is not None
        ) and self._media_kind in {"image", "gif", "video"}:
            if self._inline_widget is not None:
                yield self._inline_widget
            else:
                placeholder_text = (
                    "" if self._media_image is not None else self._media_placeholder_text()
                )
                slot = ImageWidget(
                    self._media_image,
                    classes="message-media media-cull-placeholder",
                    placeholder_text=placeholder_text,
                )
                if self._media_cell_size is not None:
                    slot.styles.width = self._media_cell_size[0]
                    slot.styles.height = self._media_cell_size[1]
                    slot._cell_box = self._media_cell_size
                if self._media_image is not None:
                    self._image_widget = slot
                else:
                    self._media_placeholder = slot
                yield slot
            if self._media_kind in {"gif", "video"} and self._media_text:
                self._hint_widget = Static(
                    Text(self._media_text, style="#86aeb2"),
                    classes="media-hint",
                    markup=False,
                )
                yield self._hint_widget
        elif self._media_text:
            self._hint_widget = Static(
                Text(self._media_text, style="#86aeb2"),
                classes="media-hint",
                markup=False,
            )
            yield self._hint_widget
        if self._album_size > 1:
            indicator = f"[{self._album_index + 1}/{self._album_size}]"
            yield Static(Text(indicator, style="#527a80"), classes="album-indicator", markup=False)
        if message.reactions and not message.unsent:
            reaction_line = Text("Reactions: ", style="#86aeb2")
            for position, reaction in enumerate(message.reactions):
                if position:
                    reaction_line.append("  ")
                label = f"{_display_emoji(reaction.emoji)} {reaction.count}"
                if reaction.mine:
                    label += " (you)"
                reaction_line.append(label, style="#5eead4" if reaction.mine else "#d7e6e8")
            yield Static(reaction_line, classes="reactions", markup=False)

    def _line_text(self, message: Message) -> Text:
        """One row's own clock, plus the sender name on the first row of a run."""
        line = sender_line(
            message,
            show_sender=self._timing.show_sender,
            time_text=self._timing.time_text,
        )
        if message.unsent:
            if len(line):
                line.append("  ")
            line.append("Message unsent", style="dim #86aeb2")
            return line
        text = view_once_flow.display_text(message)
        kind = message.attachment_kind or "file"
        # Hide generated captions for image/video; the media speaks for itself.
        if message.attachment_id and _is_generated_caption(text, kind):
            text = ""
        if text:
            if len(line):
                line.append("  ")
            line.append(text)
        return line

    def _date_separator_text(self) -> Text:
        return Text(self._timing.date_separator, style="dim #86aeb2")

    def _date_separator_row(self) -> Static:
        """The one-row day separator that opens a new day."""
        return Static(
            self._date_separator_text(),
            classes="date-separator",
            markup=False,
        )

    def _compose_tile(self) -> ComposeResult:
        """Tile mode: media box, optional play hint and reactions under it.

        No sender line (the group shows one), no album indicator (the group
        shows one counter line).  The media box always has an explicit size
        supplied by the group; a missing picture shows its loading/failed
        text wrapped inside the box.
        """
        message = self.message
        self._hint_widget = None
        self._seek_bar = None
        self._image_widget = None
        self._media_placeholder = None
        box = self._media_cell_size or (TILE_DEFAULT_WIDTH, TILE_HEIGHT)
        if self._inline_widget is not None:
            yield self._inline_widget
        else:
            placeholder_text = (
                "" if self._media_image is not None else self._media_placeholder_text()
            )
            slot = ImageWidget(
                self._media_image,
                classes="message-media media-cull-placeholder",
                placeholder_text=placeholder_text,
            )
            slot.styles.width = box[0]
            slot.styles.height = box[1]
            slot._cell_box = box
            if self._media_image is not None:
                self._image_widget = slot
            else:
                self._media_placeholder = slot
            yield slot
        if self._media_kind in {"gif", "video"} and self._media_text:
            self._hint_widget = Static(
                Text(self._media_text, style="#86aeb2"),
                classes="media-hint",
                markup=False,
            )
            self._hint_widget.styles.width = box[0]
            self._hint_widget.styles.height = 1
            yield self._hint_widget
        if message.reactions and not message.unsent:
            reactions = Static(
                self._reactions_text(message), classes="reactions", markup=False
            )
            reactions.styles.width = box[0]
            reactions.styles.height = 1
            yield reactions

    def _media_placeholder_text(self) -> str:
        """Short state text inside the reserved box, not a new height row."""
        text = self._media_text or ""
        if self._media_kind == "image":
            return text or "Loading photo..."
        if self._media_kind not in {"gif", "video"}:
            return text
        lower = text.casefold()
        if "failed" in lower:
            return "Press o to retry."
        if "not downloaded" in lower:
            return "Press o to fetch."
        if "loading" in lower:
            return text
        if text:
            return "Loading poster..."
        return "Loading video..."

    @staticmethod
    def _reactions_text(message: Message) -> Text:
        reaction_line = Text("Reactions: ", style="#86aeb2")
        for position, reaction in enumerate(message.reactions):
            if position:
                reaction_line.append("  ")
            label = f"{_display_emoji(reaction.emoji)} {reaction.count}"
            if reaction.mine:
                label += " (you)"
            reaction_line.append(label, style="#5eead4" if reaction.mine else "#d7e6e8")
        return reaction_line

    def _apply_selected_class(self, selected: bool) -> None:
        """Toggle the selection class; tiles use a border, not a background."""
        if self._tile_mode:
            self.set_class(selected, "-tile-selected")
        else:
            self.set_class(selected, "-selected")

    @property
    def _seek_bar_visible(self) -> bool:
        return self._seek_bar is not None and self._seek_bar.display

    def _sync_seek_bar(self) -> None:
        handler = getattr(self.app, "_sync_message_seek_bar", None)
        if handler is not None:
            handler(self)

    def update(
        self,
        message: Message,
        *,
        selected: bool,
        album_index: int = 0,
        album_size: int = 1,
        media_text: str | None = None,
        media_image: object | None = None,
        media_kind: str = "",
        media_cell_size: tuple[int, int] | None = None,
        timing: MessageTiming | None = None,
    ) -> bool:
        """Update in place. Returns True if a recompose is needed.

        Selection-only changes toggle the class without recomposing.
        Text/reaction changes update Static widgets in place without
        remounting the image widget.  ``timing`` None keeps the current
        sender/time/day rows, which is what tile updates rely on.
        """
        timing = self._timing if timing is None else timing
        # Selection-only change: just toggle the class, no recompose.
        if (
            message == self.message
            and media_text == self._media_text
            and media_image is self._media_image
            and media_kind == self._media_kind
            and media_cell_size == self._media_cell_size
            and album_index == self._album_index
            and album_size == self._album_size
            and timing == self._timing
        ):
            if selected != self._selected:
                self._selected = selected
                self._apply_selected_class(selected)
            self._sync_seek_bar()
            return False

        old_message = self.message
        old_media_kind = self._media_kind
        old_media_cell_size = self._media_cell_size
        old_album_size = self._album_size
        old_timing = self._timing

        self.message = message
        self._selected = selected
        self._album_index = album_index
        self._album_size = album_size
        self._media_text = media_text
        self._media_image = media_image
        self._media_kind = media_kind
        self._media_cell_size = media_cell_size
        self._timing = timing
        self._apply_selected_class(selected)
        self.set_class(album_size > 1, "-album")
        if not self._tile_mode:
            self.set_class(not timing.show_sender, "-continuation")
        timing_changed = timing != old_timing

        structure_changed = (
            (bool(old_message.reactions) != bool(message.reactions))
            or ((old_message.reply_to is None) != (message.reply_to is None))
            or (old_album_size != album_size)
            or ((old_message.unsent) != (message.unsent))
        )
        if (
            media_kind == old_media_kind
            and not structure_changed
            and self._inline_widget is None
        ):
            self._update_text_in_place(old_message, message)
            self._update_media_slot(
                media_image,
                media_cell_size,
                resize=old_media_cell_size != media_cell_size,
            )
            if timing_changed:
                self._refresh_timing_rows()
            self._sync_seek_bar()
            return False

        # An active player must survive reaction/reply/album changes.  Update
        # the surrounding text and optional rows without recomposing the row.
        if self._inline_widget is not None or self._seek_bar_visible:
            self._update_text_in_place(old_message, message)
            self._ensure_optional_rows(message)
            if timing_changed:
                self._refresh_timing_rows()
            self._sync_seek_bar()
            return False

        # Media or structure changed: full recompose.
        self.refresh(recompose=True)
        self.call_after_refresh(self._sync_seek_bar)
        return True

    def _update_media_slot(
        self,
        media_image: object | None,
        cell_size: tuple[int, int] | None,
        *,
        resize: bool,
    ) -> None:
        """Repaint or resize the existing slot; never recompose its row."""
        if self._media_kind not in {"image", "gif", "video"} or cell_size is None:
            return
        slot = self._image_widget or self._media_placeholder
        if slot is None:
            return
        placeholder = "" if media_image is not None else self._media_placeholder_text()
        if slot._image is not media_image:
            slot.set_media(media_image, placeholder_text=placeholder)
        else:
            slot.set_placeholder_text(placeholder)
        if media_image is not None:
            self._image_widget = slot
            self._media_placeholder = None
        else:
            self._image_widget = None
            self._media_placeholder = slot
        if resize or getattr(slot, "_cell_box", None) != cell_size:
            slot.styles.width = cell_size[0]
            slot.styles.height = cell_size[1]
            slot._cell_box = cell_size

    def _ensure_optional_rows(self, message: Message) -> None:
        """Add newly appearing rows while an inline player is mounted."""
        if self._tile_mode:
            # Tiles never show a reply quote or album indicator; the group
            # owns those lines.  Reactions appear under the tile.
            if (
                message.reactions
                and not message.unsent
                and not any(child.has_class("reactions") for child in self.children)
            ):
                reactions = Static(
                    self._reactions_text(message), classes="reactions", markup=False
                )
                box = self._media_cell_size or (TILE_DEFAULT_WIDTH, TILE_HEIGHT)
                reactions.styles.width = box[0]
                reactions.styles.height = 1
                self.mount(reactions)
            return
        if message.reply_to is not None and not any(
            child.has_class("reply-quote") for child in self.children
        ):
            quote = Static(
                Text(self._quote_text(), style="#86aeb2"),
                classes="reply-quote",
                markup=False,
            )
            line = next(
                (child for child in self.children if child.has_class("message-line")),
                None,
            )
            self.mount(quote, before=line if line is not None else 0)
        self._ensure_reply_thumb_strip()
        if message.reactions and not message.unsent and not any(
            child.has_class("reactions") for child in self.children
        ):
            reaction_line = Text("Reactions: ", style="#86aeb2")
            for position, reaction in enumerate(message.reactions):
                if position:
                    reaction_line.append("  ")
                label = f"{_display_emoji(reaction.emoji)} {reaction.count}"
                if reaction.mine:
                    label += " (you)"
                reaction_line.append(
                    label, style="#5eead4" if reaction.mine else "#d7e6e8"
                )
            self.mount(
                Static(reaction_line, classes="reactions", markup=False)
            )
        if self._album_size > 1 and not any(
            child.has_class("album-indicator") for child in self.children
        ):
            self.mount(Static(
                Text(
                    f"[{self._album_index + 1}/{self._album_size}]",
                    style="#527a80",
                ),
                classes="album-indicator",
                markup=False,
            ))

    def _refresh_timing_rows(self) -> None:
        """Rebuild the sender/time line and add, update or drop the day row."""
        if self._tile_mode:
            return
        line_widget = None
        separator = None
        for child in self.children:
            if child.has_class("message-line"):
                line_widget = child
            elif child.has_class("date-separator"):
                separator = child
        if line_widget is not None:
            line = self._line_text(self.message)
            current = line_widget.content
            plain = current.plain if isinstance(current, Text) else str(current)
            if plain != line.plain:
                line_widget.update(line)
        if not self._timing.date_separator:
            if separator is not None:
                separator.remove()
            return
        if separator is not None:
            if separator.content != self._date_separator_text():
                separator.update(self._date_separator_text())
            return
        row = self._date_separator_row()
        if line_widget is not None:
            self.mount(row, before=line_widget)
        else:
            self.mount(row)

    def _update_text_in_place(self, old: Message, new: Message) -> None:
        """Update Static children without remounting the image widget."""
        if old == new:
            # Media state can change while the message itself is identical.
            # Repaint only its fixed-height hint; rebuilding an unchanged
            # sender/reaction row would request a needless screen layout.
            hint = self._hint_widget
            if hint is not None:
                text = self._media_text or ""
                content = hint.content
                current = content.plain if hasattr(content, "plain") else str(content)
                if current != text:
                    hint.update(Text(text, style="#86aeb2"), layout=False)
                hint.display = bool(text) and not self._seek_bar_visible
            return
        for child in self.children:
            if not isinstance(child, Static):
                continue
            if child.has_class("message-line"):
                child.update(self._line_text(new))
            elif child.has_class("reactions"):
                if new.reactions and not new.unsent:
                    reaction_line = Text("Reactions: ", style="#86aeb2")
                    for position, reaction in enumerate(new.reactions):
                        if position:
                            reaction_line.append("  ")
                        label = f"{_display_emoji(reaction.emoji)} {reaction.count}"
                        if reaction.mine:
                            label += " (you)"
                        reaction_line.append(label, style="#5eead4" if reaction.mine else "#d7e6e8")
                    child.update(reaction_line)
                    child.display = True
                else:
                    child.display = False
            elif child.has_class("reply-quote"):
                if new.reply_to is not None:
                    self.set_reply_quote(self._quote_text())
                    child.display = True
                else:
                    child.display = False
            elif child.has_class("media-hint"):
                if self._media_text:
                    child.update(Text(self._media_text, style="#86aeb2"))
                    child.display = not self._seek_bar_visible
                else:
                    child.display = False
            elif child.has_class("album-indicator"):
                if self._album_size > 1:
                    child.update(Text(
                        f"[{self._album_index + 1}/{self._album_size}]",
                        style="#527a80",
                    ))
                    child.display = True
                else:
                    child.display = False

    @staticmethod
    def _cleanup_stock_image(widget: ImageWidget | None) -> None:
        _cleanup_image_widget(widget)

    def show_seek_bar(
        self,
        position: float,
        duration: float,
        playing: bool,
        *,
        label: str = "",
    ) -> None:
        """Show the one-row seek bar in place of the existing text hint."""
        bar = self._seek_bar
        hint = self._hint_widget
        if bar is None:
            bar = SeekBar(label)
            bar.add_class("media-seek")
            self._seek_bar = bar
            if hint is not None and hint.parent is self:
                self.mount(bar, before=hint)
            else:
                anchor = next(
                    (
                        child
                        for child in self.children
                        if child.has_class("reactions")
                        or child.has_class("album-indicator")
                    ),
                    None,
                )
                self.mount(bar, before=anchor if anchor is not None else None)
        if self._tile_mode:
            box = self._media_cell_size or (TILE_DEFAULT_WIDTH, TILE_HEIGHT)
            bar.styles.width = box[0]
        else:
            bar.styles.width = "100%"
        bar.styles.height = 1
        bar.set_label(label)
        bar.display = True
        if hint is not None:
            hint.display = False
        bar.update_state(position, duration, playing)

    def hide_seek_bar(self) -> None:
        """Restore the text hint without changing the row's one-line height."""
        bar = self._seek_bar
        if bar is not None:
            if bar.dragging:
                bar.cancel_drag()
            bar.display = False
        hint = self._hint_widget
        if hint is not None:
            hint.display = bool(self._media_text)

    def update_media_hint(self, text: str) -> None:
        """Change only the hint line, never the message or its layout."""
        self._media_text = text
        if self._seek_bar_visible:
            return
        if self._hint_widget is not None:
            self._hint_widget.update(Text(text, style="#86aeb2"), layout=False)
            self._hint_widget.display = True
            return
        hint = Static(Text(text, style="#86aeb2"), classes="media-hint", markup=False)
        if self._tile_mode:
            box = self._media_cell_size or (TILE_DEFAULT_WIDTH, TILE_HEIGHT)
            hint.styles.width = box[0]
            hint.styles.height = 1
        self._hint_widget = hint
        if self._tile_mode:
            reactions = next(
                (c for c in self.children if c.has_class("reactions")), None
            )
            if reactions is not None:
                self.mount(hint, before=reactions)
            else:
                self.mount(hint)
        else:
            self.mount(hint)

    def show_inline_player(self, player: InlineVideoWidget, hint: str) -> None:
        """Replace only the poster child, retaining its exact cell box."""
        old = self._image_widget
        self._inline_widget = player
        self._image_widget = None
        self.update_media_hint(hint)
        if old is not None:
            self.mount(player, before=old)
            self._cleanup_stock_image(old)
            old.remove()
        else:
            anchor = self._hint_widget
            self.mount(player, before=anchor if anchor is not None else 0)
        self._sync_seek_bar()

    def clear_inline_player(
        self, player: InlineVideoWidget, poster_hint: str
    ) -> None:
        """Remove a player and mount a fresh poster at the reserved cell size."""
        if self._inline_widget is not player:
            return
        self._inline_widget = None
        self.hide_seek_bar()
        player.cleanup()
        cell_size = self._media_cell_size or (player.cell_width, player.cell_height)
        self._media_cell_size = cell_size
        self._media_placeholder = None
        classes = "message-media media-cull-placeholder"
        if self._media_image is not None:
            poster = ImageWidget(self._media_image, classes=classes)
            poster.styles.width = cell_size[0]
            poster.styles.height = cell_size[1]
            poster._cell_box = cell_size
            self._image_widget = poster
            self.mount(poster, before=player)
        else:
            # The slot must stay an ImageWidget: _update_media_slot repaints
            # it through set_media(), which a plain Static does not have.
            placeholder = ImageWidget(
                None,
                classes=classes,
                placeholder_text=self._media_placeholder_text(),
            )
            placeholder.styles.width = cell_size[0]
            placeholder.styles.height = cell_size[1]
            placeholder._cell_box = cell_size
            self._media_placeholder = placeholder
            self.mount(placeholder, before=player)
        player.remove()
        self.update_media_hint(poster_hint)

    def set_album_active(self, active: bool) -> None:
        """Mark this widget as the active part of a selected album."""
        self.set_class(active, "-album-active")

    def _reply_quote_widget(self) -> Static | None:
        """The displayed reply quote of this row, if any."""
        if self.message.reply_to is None:
            return None
        for child in self.children:
            if child.has_class("reply-quote") and child.display:
                return child
        return None

    def _reply_hit(self, event: events.Click) -> int | None:
        """Album index of the quoted attachment under the pointer, if any."""
        reply_to = self.message.reply_to
        if reply_to is None or not reply_to.id:
            return None
        x = event.screen_x if event.screen_x is not None else self.region.x + event.x
        y = event.screen_y if event.screen_y is not None else self.region.y + event.y
        return self.reply_quote_hit(x, y)

    def _click_target(
        self, event: events.Click, reply_index: int | None = None
    ) -> str:
        """Classify a click without treating hints or text as media."""
        x = event.screen_x if event.screen_x is not None else self.region.x + event.x
        y = event.screen_y if event.screen_y is not None else self.region.y + event.y
        if reply_index is None:
            reply_index = self._reply_hit(event)
        if reply_index is not None:
            return "reply"
        for surface in (
            self._image_widget,
            self._media_placeholder,
            self._inline_widget,
        ):
            if surface is None or not surface.is_mounted:
                continue
            region = surface.region
            if (
                region.width > 0
                and region.height > 0
                and region.x <= x < region.right
                and region.y <= y < region.bottom
            ):
                return "media"
        hint = self._hint_widget
        if (
            self._media_kind == "audio"
            and not self._seek_bar_visible
            and hint is not None
            and hint.display
        ):
            region = hint.region
            if region.x <= x < region.right and region.y <= y < region.bottom:
                label_columns = max(8, region.width // 3)
                if x - region.x < 2 + label_columns:
                    return "audio-label"
        return "other"

    async def _on_click(self, event: events.Click) -> None:
        event.stop()
        handler = getattr(self.app, "_handle_message_click", None)
        if handler is not None:
            reply_index = self._reply_hit(event)
            handler(
                self.widget_key,
                self._album_index,
                chain=event.chain,
                click_target=self._click_target(event, reply_index),
                reply_index=reply_index or 0,
            )

    def on_seek_bar_seek_requested(self, message: SeekRequested) -> None:
        message.stop()
        handler = getattr(self.app, "_handle_seek_requested", None)
        if handler is not None:
            handler(self.widget_key, message.position, message.final)

    def on_seek_bar_pause_toggled(self, message: PauseToggled) -> None:
        message.stop()
        handler = getattr(self.app, "_handle_seek_pause", None)
        if handler is not None:
            handler(self.widget_key)


class ConversationView(VerticalScroll):
    """A focusable, scrollable message list with ID-based selection."""

    can_focus = True
    _clear_selection_after_scroll = False

    def _scroll_to(
        self,
        x: float | None = None,
        y: float | None = None,
        **kwargs,
    ) -> bool:
        """Check selection after a user scroll, including animated scrolls."""
        check_selection = self._clear_selection_after_scroll
        self._clear_selection_after_scroll = False
        anchor = None
        if check_selection:
            capture = getattr(self.app, "_capture_selection_scroll_anchor", None)
            if capture is not None:
                anchor = capture()
        if anchor is not None:
            previous = kwargs.get("on_complete")

            def completed():
                try:
                    if previous is not None:
                        return previous()
                finally:
                    handler = getattr(
                        self.app, "_clear_selection_after_user_scroll", None
                    )
                    if handler is not None:
                        handler(anchor)

            kwargs["on_complete"] = completed
        return super()._scroll_to(x, y, **kwargs)

    @property
    def is_pinned(self) -> bool:
        """True while the view follows the newest message."""
        return self.is_anchored and not self._anchor_released

    async def _on_key(self, event: events.Key) -> None:
        handler = getattr(self.app, "_handle_message_log_key", None)
        if handler is not None:
            await handler(event)

    async def _on_click(self, event: events.Click) -> None:
        if event.widget is self:
            self.focus()

    def _on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        """Wheel up: mark user scroll intent and check near-top history load.

        Plain (non-async) method: Textual dispatches the handler of every
        class in the MRO, so the base scroll behavior still runs.  Calling
        super() here would scroll twice.  The history hold is NOT released
        here; _on_conversation_scroll moves it by the scroll delta instead.
        """
        app = self.app
        sixel_hook = getattr(app, "_enter_sixel_fast_scroll", None)
        if sixel_hook is not None:
            sixel_hook()
        # Check BEFORE marking intent: the retry gap is measured from the
        # previous input event, not this one.
        checker = getattr(app, "_maybe_load_history_near_top", None)
        if checker is not None:
            checker()
        marker = getattr(app, "_mark_user_scroll_intent", None)
        if marker is not None:
            marker()

    def _on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        """Wheel down: mark user scroll intent."""
        sixel_hook = getattr(self.app, "_enter_sixel_fast_scroll", None)
        if sixel_hook is not None:
            sixel_hook()
        marker = getattr(self.app, "_mark_user_scroll_intent", None)
        if marker is not None:
            marker()

    def _on_scroll_to(self, message) -> None:
        """Scrollbar drag: mark user intent.  Base Widget handler scrolls."""
        marker = getattr(self.app, "_mark_user_scroll_intent", None)
        if marker is not None:
            marker()

    def _on_scroll_up(self, message) -> None:
        """Scrollbar up button: mark user intent.  Base handler scrolls."""
        marker = getattr(self.app, "_mark_user_scroll_intent", None)
        if marker is not None:
            marker()

    def _on_scroll_down(self, message) -> None:
        """Scrollbar down button: mark user intent.  Base handler scrolls."""
        marker = getattr(self.app, "_mark_user_scroll_intent", None)
        if marker is not None:
            marker()

    def _size_updated(
        self,
        size: Size,
        virtual_size: Size,
        container_size: Size,
        layout: bool = True,
    ) -> bool:
        """Re-apply the history hold when virtual_size changes.

        Photos loading above the viewport grow virtual_size without going
        through _render_messages.  The apply runs synchronously after
        super(): virtual_size and widget virtual_region are current here.
        """
        if (
            size == self._size
            and virtual_size == self.virtual_size
            and container_size == self._container_size
        ):
            return False
        changed = super()._size_updated(size, virtual_size, container_size, layout)
        if changed:
            handler = getattr(self.app, "_on_history_layout_changed", None)
            if handler is not None:
                handler()
        return changed

    def watch_virtual_size(self, old_value: Size, new_value: Size) -> None:
        """Synchronously shift scroll_y when content above the viewport grows.

        Fires when virtual_size is set during layout, before the compositor
        update and paint.  When a history hold is active, growth from
        prepended messages or photos loading above shifts everything down;
        adjusting scroll_y here keeps the held widget at the same screen row
        in the same paint cycle, without waiting for a deferred callback.
        The deferred _apply_history_hold still runs afterwards to fine-tune
        using exact widget positions.
        """
        delta = new_value.height - old_value.height
        if delta == 0:
            return
        handler = getattr(self.app, "_on_history_virtual_size_changed", None)
        if handler is not None:
            handler(delta)

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        if round(old_value) == round(new_value):
            return
        handler = getattr(self.app, "_on_conversation_scroll", None)
        if handler is not None:
            handler(old_value, new_value)


class FixedWidthInput(Input):
    """Single-line input whose per-edit virtual_size update is layout-free.

    Textual's Input assigns ``virtual_size`` on every edit and that reactive
    requests a full screen layout.  A single-line field's width never depends
    on its content, so the layout is pure waste; cursor scrolling inside the
    field is driven by ``scroll_to_region`` and keeps working.
    """

    virtual_size = Reactive(Size(0, 0), layout=False)


_PASTE_KEYS = frozenset(
    {"ctrl+v", "alt+v", "alt+shift+v", "alt+shift+V", "ctrl+shift+v"}
)


class ComposerInput(FixedWidthInput):
    """Single-line composer which enters message selection on Up."""

    async def _on_key(self, event: events.Key) -> None:
        if event.key == "up":
            handler = getattr(self.app, "_handle_composer_up", None)
            if handler is not None and handler(event):
                return
        elif event.key == "enter":
            handler = getattr(self.app, "_handle_composer_enter_key", None)
            if handler is not None and handler(event):
                return
        elif event.key in _PASTE_KEYS:
            handler = getattr(self.app, "_handle_ctrl_v", None)
            if handler is not None and handler(event):
                return
        elif event.key == "backspace" and self.value == "":
            handler = getattr(self.app, "_handle_composer_empty_backspace", None)
            if handler is not None and handler(event):
                return
        elif event.key == "tab":
            handler = getattr(self.app, "_handle_composer_tab", None)
            if handler is not None and handler(event):
                return
        await super()._on_key(event)

    def _on_paste(self, event: events.Paste) -> None:
        handler = getattr(self.app, "_handle_paste_event", None)
        if handler is not None and handler(event.text):
            event.stop()
            event.prevent_default()
            return

    def _on_mouse_down(self, event: events.MouseDown) -> None:
        handler = getattr(self.app, "_clear_selection_on_user_composer_focus", None)
        if handler is not None:
            handler()


class SearchInput(FixedWidthInput):
    """Inbox search field whose Up/Down move the conversation highlight."""

    async def _on_key(self, event: events.Key) -> None:
        if event.key in {"up", "down"}:
            handler = getattr(self.app, "_handle_search_move", None)
            if handler is not None and handler(event.key):
                return
        await super()._on_key(event)


class AttachmentItem(ListItem):
    """One attachment in the keyboard-accessible save picker."""

    def __init__(self, message: Message, position: int) -> None:
        kind = message.attachment_kind or "file"
        text = str(message.text)
        if _is_generated_caption(text, kind):
            text = _kind_label(kind)
        label = Text(f"{position}. {message.sender}: {text}")
        super().__init__(Label(label))
        self.attachment_id = str(message.attachment_id)


class AttachmentPicker(ModalScreen[str | None]):
    """Choose one of the current thread's attachments with the keyboard."""

    CSS = """
    AttachmentPicker { align: center middle; background: #071418 80%; }
    AttachmentPicker #attachment-dialog {
        width: 72; max-width: 100%; height: auto; max-height: 100%;
        padding: 1 1 0 1; background: #0b2227; border: round #28545a;
    }
    AttachmentPicker #attachment-title {
        height: 1; color: #5eead4; text-style: bold;
        overflow: hidden; text-overflow: ellipsis;
    }
    AttachmentPicker #attachment-list {
        height: auto; max-height: 16; margin-top: 1;
        background: #071418; border: round #28545a;
    }
    AttachmentPicker #attachment-list:focus { border: round #5eead4; }
    AttachmentPicker AttachmentItem {
        height: auto; min-height: 1; padding: 0 1;
        background: #0d2026; color: #d7e6e8;
    }
    AttachmentPicker AttachmentItem.-highlight { background: #17494d; color: #ffffff; }
    AttachmentPicker #attachment-help {
        height: 1; margin-top: 1; color: #86aeb2;
        overflow: hidden; text-overflow: ellipsis;
    }
    """

    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]

    def __init__(self, messages: list[Message], title: str) -> None:
        super().__init__()
        self._attachments = [m for m in messages if m.attachment_id]
        self._title = str(title)

    def compose(self) -> ComposeResult:
        with Vertical(id="attachment-dialog"):
            yield Static(
                Text(f"Save attachment | {self._title}", style="bold #5eead4"),
                id="attachment-title", markup=False,
            )
            yield ListView(
                *(AttachmentItem(m, p) for p, m in enumerate(self._attachments, start=1)),
                id="attachment-list",
            )
            yield Static(
                Text("Up/Down choose | Enter select | Esc cancel"),
                id="attachment-help", markup=False,
            )

    def on_mount(self) -> None:
        attachments = self.query_one("#attachment-list", ListView)
        attachments.index = 0 if self._attachments else None
        attachments.focus()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if event.list_view.id != "attachment-list":
            return
        event.stop()
        if isinstance(event.item, AttachmentItem):
            self.dismiss(event.item.attachment_id)

    def action_cancel(self) -> None:
        self.dismiss(None)


def new_messages_label(count: int) -> str:
    """The badge and hint text for ``count`` pending arrivals."""
    return f"↓ {count} new" if count < 100 else "↓ 99+ new"


class NewMessagesButton(Static):
    """The clickable "↓ N new" strip between the log and the reply bar."""

    can_focus = False

    def __init__(self) -> None:
        super().__init__(Text(""), id="new-messages", markup=False)
        self._count = 0

    @property
    def count(self) -> int:
        return self._count

    def set_count(self, count: int) -> None:
        if count == self._count:
            return
        self._count = count
        if count <= 0:
            self.update(Text(""))
            self.display = False
            return
        self.update(Text(new_messages_label(count)))
        self.display = True

    def on_click(self, event: events.Click) -> None:
        event.stop()
        handler = getattr(self.app, "_jump_to_latest", None)
        if handler is not None:
            handler()


class MessengerApp(App[None]):
    """A two-pane messenger that explicitly opens chats before reading them."""

    TITLE = "M/TUI"
    SUB_TITLE = "Dark ink messenger"
    AUTO_REFRESH_SECONDS = 3.0
    NARROW_WIDTH = 76
    TIGHT_HEIGHT = 24
    NEW_MESSAGE_ID_LIMIT = 1000
    MALLOC_TRIM_INTERVAL = 3.0
    MESSAGE_WINDOW_MINIMUM = 80
    MESSAGE_WINDOW_GROW = 40
    MESSAGE_WINDOW_TRIM_TARGET = 80
    MESSAGE_WINDOW_TRIM_THRESHOLD = 200
    MESSAGE_WINDOW_IDLE_SECONDS = 4.0
    HISTORY_PAINT_MAX_WITHHELD = 3
    HISTORY_PAINT_MAX_SECONDS = 0.05
    # Reply thumbnails kept decoded off-screen; active ones are never evicted.
    _MAX_REPLY_THUMBS = 64

    CSS = """
    Screen { background: #071418; color: #d7e6e8; }
    #panes { height: 1fr; min-height: 0; }
    #inbox-pane {
        width: 36; min-width: 25; max-width: 46; height: 1fr;
        border-right: tall #1d4a4f; background: #09191e;
    }
    #inbox-meta { height: 2; padding: 1 1 0 1; }
    #inbox-heading { width: 1fr; color: #5eead4; text-style: bold; }
    #inbox-count { width: auto; color: #86aeb2; }
    #search {
        margin: 0 1 1 1; background: #0e242a; color: #e6f4f3;
        border: round #28545a;
    }
    #search:focus { border: round #5eead4; background: #103037; }
    #inbox {
        height: 1fr; margin: 0 1 1 1; background: transparent;
        overflow-y: auto;
    }
    #inbox:focus { border: round #2f6f73; }
    ConversationItem {
        height: auto; min-height: 3; margin: 0 0 1 0; padding: 0 1;
        background: #0d2026; color: #d7e6e8; border-left: tall #28545a;
        overflow: hidden; text-wrap: nowrap; text-overflow: ellipsis;
    }
    ConversationItem.-highlight { background: #123a3e; border-left: tall #5eead4; }
    #inbox:focus ConversationItem.-highlight { background: #17494d; color: #ffffff; }
    #chat-pane {
        width: 1fr; height: 1fr; min-width: 0; background: #071418;
    }
    #chat-title {
        height: 2; padding: 1 2 0 2; color: #e6f4f3; text-style: bold;
        overflow: hidden; text-overflow: ellipsis;
    }
    #history-status {
        height: auto; min-height: 0; max-height: 2; padding: 0 2;
        color: #86aeb2; overflow: hidden; text-overflow: ellipsis;
    }
    #history-status.-loading { color: #5eead4; }
    #history-status.-error { color: #fecdd3; }
    #conversation {
        height: 1fr; min-height: 0; margin: 0 1; padding: 1 1;
        background: #0a1b20; color: #d7e6e8; border: round #28545a;
        scrollbar-color: #2f6f73 #0a1b20; scrollbar-size-vertical: 1;
    }
    #conversation:focus { border: round #5eead4; }
    MessageWidget {
        height: auto; width: 1fr; padding: 0 1; margin-bottom: 1;
    }
    MessageWidget.-selected { background: #123a3e; }
    #conversation:focus MessageWidget.-selected { background: #17494d; }
    MessageWidget .reply-quote {
        height: auto; max-height: 2; color: #86aeb2;
        text-wrap: nowrap; text-overflow: ellipsis;
    }
    MessageWidget .reply-thumb, MediaGroup .reply-thumb {
        margin: 0; overflow: hidden; color: #86aeb2;
    }
    MessageWidget .message-line { height: auto; width: 1fr; }
    MessageWidget .message-media {
        height: auto; max-height: 16; width: auto; max-width: 100%;
        margin-top: 1;
    }
    MessageWidget .media-hint { height: 1; color: #86aeb2; }
    MessageWidget .media-seek { height: 1; }
    MessageWidget .reactions { height: 1; color: #86aeb2; }
    MessageWidget .album-indicator { height: 1; color: #527a80; }
    MessageWidget.-album-active { border-left: tall #5eead4; }
    MessageWidget.-tile {
        width: auto; height: auto; padding: 0; border: blank; margin: 0;
        background: transparent;
    }
    MessageWidget.-tile .message-media {
        margin-top: 0;
    }
    MessageWidget.-tile .media-cull-placeholder {
        overflow: hidden; color: #86aeb2;
    }
    MessageWidget.-tile .media-hint {
        height: 1; overflow: hidden; text-overflow: ellipsis;
    }
    MessageWidget.-tile .reactions {
        height: 1; overflow: hidden; text-overflow: ellipsis;
    }
    MessageWidget.-tile-selected {
        border: heavy #5eead4; background: #123a3e;
    }
    #new-messages {
        display: none; height: 1; margin: 0 1; padding: 0 1;
        background: #123a3e; color: #99f6e4; text-style: bold;
        border-left: tall #5eead4; text-wrap: nowrap; text-overflow: ellipsis;
    }
    #reply-bar {
        display: none; height: auto; max-height: 2; margin: 1 1 0 1;
        padding: 0 1; background: #0b2227; color: #86aeb2; overflow-y: auto;
        text-wrap: nowrap; text-overflow: ellipsis;
    }
    #reply-bar.visible { display: block; }
    #staging-strip {
        display: none; height: auto; max-height: 3; margin: 0 1;
        padding: 0; background: #071418; scrollbar-size-horizontal: 0;
    }
    #staging-strip.visible { display: block; }
    #staging-strip.compact { max-height: 1; }
    Screen.has-staged #composer { margin-top: 0; }
    Screen.has-staged.short #composer { margin: 0 1; }
    #composer {
        margin: 1; background: #0e242a; color: #e6f4f3;
        border: round #28545a;
    }
    #composer:focus { border: round #5eead4; background: #103037; }
    #composer:disabled {
        color: #86aeb2; border: round #1d4a4f; background: #0a1b20;
    }
    #status {
        height: auto; min-height: 1; max-height: 3; padding: 0 1;
        background: #0b2227; color: #a9c7ca; overflow-y: auto;
    }
    #status.busy { color: #5eead4; }
    #status.ok { color: #99f6e4; }
    #status.error {
        color: #fecdd3; background: #3b1720; text-style: bold;
    }
    #shortcuts {
        height: auto; min-height: 1; max-height: 3; padding: 0 1;
        background: #071418; color: #6f969b; overflow-y: auto;
    }
    Screen.narrow #inbox-pane {
        width: 100%; min-width: 0; max-width: 100%;
        border-right: none;
    }
    Screen.narrow #chat-pane {
        display: none; width: 100%;
    }
    Screen.narrow.chat-open #inbox-pane {
        display: none;
    }
    Screen.narrow.chat-open #chat-pane {
        display: block;
    }
    Screen.narrow #chat-title {
        padding: 1 1 0 1;
    }
    Screen.narrow #conversation {
        margin: 0;
    }
    Screen.narrow #composer {
        margin: 1 0;
    }
    Screen.narrow #staging-strip {
        margin: 0;
    }
    Screen.narrow.has-staged #composer { margin-top: 0; }
    Screen.narrow.has-staged.short #composer { margin: 0; }
    Screen.narrow.searching #inbox-pane {
        display: block;
    }
    Screen.narrow.searching #chat-pane {
        display: none;
    }
    Screen.narrow #new-messages {
        margin: 0;
    }
    Screen.tight #chat-title {
        height: 1; padding: 0 1;
    }
    Screen.tight #history-status {
        max-height: 1; padding: 0 1;
    }
    Screen.tight #conversation {
        padding: 0 1;
    }
    Screen.tight #inbox-meta {
        height: 1; padding: 0 1;
    }
    Screen.tight #status, Screen.tight #shortcuts {
        max-height: 2;
    }
    Screen.tight #composer {
        margin: 0 1;
    }
    Screen.tight.narrow #composer {
        margin: 0;
    }
    Screen.tight #new-messages {
        margin: 0 1;
    }
    Screen.tight.narrow #new-messages {
        margin: 0;
    }
    """

    BINDINGS = [
        Binding("ctrl+q", "quit", "Quit", show=False),
        Binding("ctrl+r", "refresh", "Refresh", show=False),
        Binding("escape", "back", "Back", show=False),
        Binding("ctrl+end", "latest", "Newest message", show=False),
        Binding("/", "search", "Search", show=False),
        Binding("f2", "emoji", "Emoji", show=False),
        Binding("f3", "send_image", "Send image", show=False),
        Binding("f4", "send_file", "Send file", show=False),
        Binding("f5", "save_attachment", "Save attachment", show=False),
        Binding("f6", "cycle_view_once", "View once", show=False),
    ]

    def __init__(
        self,
        backend: Backend,
        *,
        demo: bool = False,
        inline_audio_output: str | None = None,
    ) -> None:
        super().__init__()
        self.backend = backend
        self.demo = demo
        self._inline_audio_output = (
            inline_audio_output
            if inline_audio_output is not None
            else os.environ.get("M_TUI_INLINE_AUDIO_OUTPUT")
        )
        self.close_error: Exception | None = None

        self._conversations: list[Conversation] = []
        self._visible_conversations: list[Conversation] = []
        self._selected_id: str | None = None
        self._highlighted_id: str | None = None
        self._rendered_thread_id: str | None = None
        self._current_messages: list[Message] = []
        self._message_cursor_id: str | None = None
        self._message_cursor_thread_id: str | None = None
        self._rendered_cursor_id: str | None = None
        self._reply_target: tuple[str, str, ReplyTo] | None = None
        self._drafts: dict[str, str] = {}
        self._draft_cursors: dict[str, int] = {}
        self._reply_drafts: dict[str, tuple[str, str, ReplyTo]] = {}
        self._pending_composer_values: list[str] = []
        # The Meta AI hint the shortcuts bar is showing, so a keystroke that
        # leaves it unchanged does not re-render the bar.
        self._meta_ai_hint_state = ""
        # Arrivals seen while reading above the newest message, per chat.
        self._new_message_ids: dict[str, list[str]] = {}

        self._backend_lock = asyncio.Lock()
        self._inbox_lock = asyncio.Lock()
        self._conversation_generation = 0
        self._message_generation = 0
        self._send_generation = 0
        self._transfer_generation = 0
        self._modal_generation = 0
        self._started = False
        self._shutting_down = False
        self._close_started = False
        self._sending = False
        self._send_submission_active = False
        self._send_submission_finished_at = 0.0
        self._transferring = False
        self._modal_depth = 0
        self._refreshing = False
        self._loading_messages = False
        self._auto_refresh_running = False
        self._focus_composer_when_idle = False

        self._staging = StagingStore()
        self._clipboard_runner = None
        self._clipboard_environ = None
        self._clipboard_which = None
        self._clipboard_reading = False
        self._clipboard_generation = 0
        self._last_paste_handled_at = 0.0
        self._app_focused = True
        self._win_ctrl_v_down = False
        self._win_ctrl_v_timer: Timer | None = None
        self._thumbnail_workers: dict[int, object] = {}

        self._ui_ready = False
        self._width = 80
        self._status_priority = 0
        self._refresh_timer: Timer | None = None
        self._first_refresh_running = False
        self._gc_dirty_timer: Timer | None = None
        self._decode_slots = asyncio.Semaphore(2)
        self._last_malloc_trim = 0.0
        self._malloc_trim_task: asyncio.Task | None = None
        self._malloc_trim_timer: Timer | None = None
        self._malloc_trim_pending = False
        self._media_decode_box: dict[str, tuple[int, int]] = {}
        self._media_size_cache = MediaSizeCache(media_cache_dir())
        self._media_size_cache_loaded = False
        self._media_size_flush_timer: Timer | None = None
        self._media_size_flush_running = False
        self._media_size_flush_lock = asyncio.Lock()
        self._media_learned_sizes: set[str] = set()
        self._pending_media_boxes: dict[
            tuple[str, str, str, int], tuple[int, int]
        ] = {}
        self._media_box_timer: Timer | None = None
        self._image_prepare_workers: dict[tuple[int, int], object] = {}
        self._history_paint_pending: set[str] = set()
        self._history_paint_scheduled: set[str] = set()
        self._history_paint_withheld: dict[str, int] = {}
        self._history_paint_started: dict[str, float] = {}
        self._history_paint_timers: dict[str, Timer] = {}
        self._history_paint_releasing = False
        self._history_paint_suppress = False

        self._message_widgets: dict[tuple[str, str, int], MessageWidget] = {}
        self._media_groups: list[MediaGroup] = []
        self._message_window: WindowSlice[tuple[str, str, int]] = WindowSlice(0, 0, ())
        self._window_extension_pending = False
        self._window_extension_token = 0
        self._window_trim_timer: Timer | None = None
        self._window_trim_token = 0

        self._media_ready: dict[str, Path] = {}
        self._media_images: dict[str, PILImage.Image] = {}
        self._media_poster: dict[str, Path] = {}
        self._media_poster_images: dict[str, PILImage.Image] = {}
        self._media_poster_failed: set[str] = set()
        self._media_duration: dict[str, float] = {}
        self._media_detected: dict[str, str] = {}
        self._media_loading: set[str] = set()
        self._media_revalidating: set[str] = set()
        self._media_image_loading: set[str] = set()
        self._media_failed: set[str] = set()
        self._media_errors: dict[str, str] = {}
        self._media_download_attempts: dict[str, int] = {}
        self._media_retry_pending: dict[str, tuple[str, str]] = {}
        self._media_manual_retry: set[str] = set()
        self._media_queue: list[tuple[str, str, str]] = []
        self._media_queue_thread: str | None = None
        self._media_worker_running = False
        self._media_worker_paused = False
        self._media_wanted: set[str] = set()
        self._media_wanted_widgets: set[tuple[str, str, int]] = set()
        self._media_active: set[str] = set()
        self._media_active_widgets: set[tuple[str, str, int]] = set()
        self._media_manual_wanted: set[str] = set()
        self._media_manual_widgets: set[tuple[str, str, int]] = set()
        self._media_viewer_key: str | None = None
        self._media_viewer_opening = False
        self._media_viewer_widget: tuple[str, str, int] | None = None
        self._media_viewer_message_id: str | None = None
        self._media_viewer_resume_inline: tuple | None = None
        self._media_viewer_scroll: Offset | None = None
        self._media_viewer_focus: object | None = None
        self._media_cull_timer: Timer | None = None
        self._media_cull_max_timer: Timer | None = None
        self._media_wanted_clock = 0
        self._media_last_wanted: dict[str, int] = {}
        self._media_decoded_bytes: dict[str, int] = {}
        self._media_cell_sizes: dict[
            tuple[str, str, str, int], tuple[int, int]
        ] = {}
        self._media_cell_width: int | None = None
        self._media_displayed: set[tuple[str, str, str, int]] = set()
        self._media_decode_workers: dict[str, object] = {}
        self._media_decode_threads: dict[str, str] = {}
        self._media_load_tokens: dict[str, int] = {}
        self._media_load_token_counter = 0
        self._album_cursor: dict[str, int] = {}
        # Reply thumbnails: quoted targets, reserved boxes, small decodes.
        self._reply_targets: dict[str, list[Message]] = {}
        self._reply_thumb_targets: dict[str, Message] = {}
        self._reply_thumb_boxes: dict[tuple[str, int], tuple[int, int]] = {}
        self._reply_thumbs: dict[
            str, tuple[tuple[int, int], PILImage.Image]
        ] = {}
        self._reply_thumb_active: set[str] = set()
        self._reply_thumb_failed: set[str] = set()
        self._reply_thumb_loading: dict[str, int] = {}
        self._reply_thumb_width: int | None = None
        self._reply_click_chain = False

        self._kitty_graphics = _kitty_graphics_supported()
        self._sixel_graphics = _sixel_graphics_supported()
        self._sixel_fast_scroll = False
        self._sixel_settle_timer: Timer | None = None
        self._last_activity_at = time.monotonic()
        self._idle_poll_skip = 0
        self._last_refresh_failed = False
        self._inline_player: InlineVideoController | None = None
        self._inline_resume_after_modal = False
        self._inline_resize_generation = 0
        self._inline_pending_resize: tuple | None = None
        self._inline_missing_mpv_notified = False
        self._audio_player: AudioPlayer | None = None
        self._audio_timer: Timer | None = None
        self._native_mpv_proc: subprocess.Popen[bytes] | None = None
        self._native_mpv_conf_dir: Path | None = None
        self._native_mpv_task: asyncio.Task[None] | None = None
        self._win_gdi_player: object | None = None

        # -- older-message history state -----------------------------------
        self._history_loading: set[str] = set()
        self._history_exhausted: set[str] = set()
        self._history_error: dict[str, str] = {}
        self._history_generation = 0
        # thread_id -> (widget_key, row_offset_within_viewport)
        self._history_hold: dict[str, tuple[tuple[str, str, int], int]] = {}
        self._history_scroll_adjustment = False
        # Infinite-scroll gesture tracking.
        # Monotonic time of the last user wheel/key/scroll input event.
        self._last_user_input_time = 0.0
        # Monotonic time of the last user scroll intent (wheel/key/scrollbar).
        # Scroll changes within ~1 s of this are treated as user-caused.
        self._user_scroll_intent_at = 0.0
        # True after a result that was not "loaded with added > 0"; the next
        # request needs a >0.4 s pause since the last input AND y <= 0.
        self._history_gesture_failed = False
        # True when pin_required arrived while near-top (y > 0); the dialog
        # opens only on a new user request at the actual top (y <= 0).
        self._history_pin_deferred = False
        # Whether the in-flight history request was made at y <= 0.
        self._history_request_at_top = True

    def compose(self) -> ComposeResult:
        inbox_heading = "INBOX (DEMO)" if self.demo else "INBOX"
        yield Horizontal(
            Vertical(
                Horizontal(
                    Static(Text(inbox_heading, style="bold"), id="inbox-heading"),
                    Static(Text("0"), id="inbox-count"),
                    id="inbox-meta",
                ),
                SearchInput(placeholder="Search conversations", id="search"),
                InboxListView(id="inbox"),
                id="inbox-pane",
            ),
            Vertical(
                Static(Text("No conversation open"), id="chat-title"),
                Static(Text(""), id="history-status", markup=False),
                ConversationView(id="conversation"),
                NewMessagesButton(),
                Static(Text(""), id="reply-bar", markup=False),
                StagingStrip(id="staging-strip"),
                ComposerInput(
                    placeholder="Select a conversation to reply",
                    id="composer",
                    disabled=True,
                    select_on_focus=False,
                ),
                id="chat-pane",
            ),
            id="panes",
        )
        yield Static(Text("Starting backend..."), id="status")
        yield Static(Text(""), id="shortcuts")

    async def on_mount(self) -> None:
        self._ui_ready = True
        self._width = self.size.width
        self._render_welcome()
        self._apply_responsive()
        self.query_one("#inbox", ListView).focus()
        gc_tune.install()
        self.run_worker(
            self._initialize_media_size_cache(),
            name="m-tui-media-sizes",
            exclusive=False,
            exit_on_error=False,
        )
        # Paint the UI at once; the first refresh runs in a worker so a slow
        # backend start never delays the first paint.  Polling starts only
        # after that first refresh has finished.
        self._set_status("Connecting...", tone="busy", priority=1, force=True)
        self._first_refresh_running = True
        self.run_worker(
            self._first_refresh(),
            name="m-tui-first-refresh",
            exclusive=False,
            exit_on_error=False,
        )
        self.run_worker(
            run_off_ui(cleanup_stale_temp_dirs),
            name="m-tui-paste-cleanup",
            exclusive=False,
            exit_on_error=False,
        )
        if os.name == "nt" and not self.is_headless and self._win_ctrl_v_timer is None:
            self._win_ctrl_v_down = is_windows_ctrl_v_pressed()
            self._win_ctrl_v_timer = self.set_interval(
                0.04, self._poll_windows_ctrl_v
            )

    async def _first_refresh(self) -> None:
        """First conversation refresh, off the mount path.

        Starts the polling timer only after it finishes, so a poll can never
        run in parallel with or before the first refresh.
        """
        try:
            await self._refresh_conversations(manual=True, connecting=True)
        finally:
            self._first_refresh_running = False
        if not self._shutting_down and self._refresh_timer is None:
            self._refresh_timer = self.set_interval(
                self.AUTO_REFRESH_SECONDS, self._refresh_tick,
            )

    async def on_event(self, event: events.Event) -> None:
        # Every raw input event passes through here before being forwarded;
        # note it so idle-time GC collections never interrupt typing,
        # scrolling or clicks.
        if isinstance(event, (events.InputEvent, events.Paste)):
            gc_tune.note_input()
            self._last_activity_at = time.monotonic()
            self._idle_poll_skip = 0
        await super().on_event(event)

    def call_after_refresh(self, callback: Callable, *args, **kwargs) -> bool:
        """Prevent an already queued callback from touching a closing app."""
        def guarded():
            if getattr(self, "_shutting_down", False):
                return None
            return callback(*args, **kwargs)

        return super().call_after_refresh(guarded)

    def _mounted_conversation(self) -> ConversationView | None:
        if self._shutting_down:
            return None
        try:
            view = self.query_one("#conversation", ConversationView)
        except NoMatches:
            return None
        return view if view.is_mounted else None

    def _display(self, screen, renderable) -> None:
        """Briefly withhold inconsistent history frames, never indefinitely."""
        if self._history_paint_suppress:
            return
        if self._history_paint_releasing:
            super()._display(screen, renderable)
            return
        thread_id = self._selected_id
        if self._history_paint_pending:
            if self._history_paint_bypass(screen, thread_id):
                self._open_history_paint(screen, renderable)
                return
            if renderable is not None and thread_id in self._history_paint_pending:
                if (
                    self._history_paint_consistent(thread_id)
                    or self._history_paint_hold_unreachable(thread_id)
                ):
                    self._open_history_paint(screen, renderable)
                    return
                started = self._history_paint_started.setdefault(
                    thread_id, time.monotonic()
                )
                withheld = self._history_paint_withheld.get(thread_id, 0) + 1
                self._history_paint_withheld[thread_id] = withheld
                if (
                    withheld >= self.HISTORY_PAINT_MAX_WITHHELD
                    or time.monotonic() - started >= self.HISTORY_PAINT_MAX_SECONDS
                ):
                    self._release_history_paints(refresh=True)
                    return
                self._schedule_gated_history_paint(thread_id)
                return
        super()._display(screen, renderable)

    def _history_paint_bypass(self, screen, thread_id: str | None) -> bool:
        """True when gating could hide a modal, another thread, or old screen."""
        stack = self._screen_stack
        if self._modal_depth or len(stack) > 1 or not stack or screen is not stack[-1]:
            return True
        return any(
            pending != thread_id or pending != self._rendered_thread_id
            for pending in self._history_paint_pending
        )

    def _history_paint_consistent(self, thread_id: str) -> bool:
        view = self._mounted_conversation()
        if view is None:
            return True
        if view.is_pinned:
            if view.scroll_offset.y < view.max_scroll_y:
                return False
            keys = self._message_window.keys
            if not keys:
                return True
            widget = self._message_widgets.get(keys[-1])
            if widget is None:
                return False
            viewport = view.scrollable_content_region
            return widget.region.bottom <= viewport.bottom + 1
        hold = self._history_hold.get(thread_id)
        if hold is None:
            return True
        widget_key, row_offset = hold
        widget = self._message_widgets.get(widget_key)
        if widget is None:
            return False
        expected = view.scrollable_content_region.y + row_offset
        return abs(widget.region.y - expected) <= 1

    def _history_paint_hold_unreachable(self, thread_id: str) -> bool:
        hold = self._history_hold.get(thread_id)
        if hold is None:
            return False
        widget_key, row_offset = hold
        widget = self._message_widgets.get(widget_key)
        if widget is None:
            return True
        view = self._mounted_conversation()
        if view is None:
            return True
        target_y = self._view_region(widget).y - row_offset
        return target_y < 0 or target_y > view.max_scroll_y

    def _mark_history_paint_pending(self, thread_id: str) -> None:
        if self._shutting_down or self._history_paint_releasing:
            return
        if thread_id not in self._history_paint_pending:
            self._history_paint_pending.add(thread_id)
            self._history_paint_withheld[thread_id] = 0
            self._history_paint_started[thread_id] = time.monotonic()
        self._schedule_gated_history_paint(thread_id)

    def _schedule_gated_history_paint(self, thread_id: str) -> None:
        if thread_id not in self._history_paint_pending or self._shutting_down:
            return
        if thread_id not in self._history_paint_scheduled:
            self._history_paint_scheduled.add(thread_id)
            self.call_after_refresh(self._continue_gated_history_paint, thread_id)
        if thread_id not in self._history_paint_timers:
            self._history_paint_timers[thread_id] = self.set_timer(
                self.HISTORY_PAINT_MAX_SECONDS,
                lambda: self._expire_gated_history_paint(thread_id),
            )

    def _continue_gated_history_paint(self, thread_id: str) -> None:
        self._history_paint_scheduled.discard(thread_id)
        if thread_id not in self._history_paint_pending or self._shutting_down:
            return
        if self._mounted_conversation() is None:
            self._clear_history_paint_state()
            return
        stack = self._screen_stack
        screen = stack[-1] if stack else None
        started = self._history_paint_started.get(thread_id, time.monotonic())
        if (
            self._history_paint_bypass(screen, thread_id)
            or self._history_paint_consistent(thread_id)
            or self._history_paint_hold_unreachable(thread_id)
        ):
            self._release_history_paints()
            return
        if time.monotonic() - started >= self.HISTORY_PAINT_MAX_SECONDS:
            self._release_history_paints(refresh=True)
            return
        self._apply_history_hold(thread_id)
        view = self._mounted_conversation()
        if thread_id in self._history_paint_pending and view is not None:
            view.refresh(layout=True)

    def _expire_gated_history_paint(self, thread_id: str) -> None:
        if self._shutting_down:
            return
        if thread_id in self._history_paint_pending:
            self._release_history_paints(refresh=True)

    def _clear_history_paint_state(self) -> None:
        pending = tuple(self._history_paint_pending)
        for timer in self._history_paint_timers.values():
            timer.stop()
        self._history_paint_timers.clear()
        self._history_paint_pending.clear()
        self._history_paint_scheduled.clear()
        self._history_paint_withheld.clear()
        self._history_paint_started.clear()
        if not self._shutting_down:
            for pending_thread in pending:
                hold = self._history_hold.get(pending_thread)
                if hold is not None and hold[0] not in self._message_widgets:
                    # A window trim may have unmounted the row. Recreate it if
                    # it still exists; _apply_history_hold drops deleted rows.
                    self.call_after_refresh(self._apply_history_hold, pending_thread)

    def _open_history_paint(self, screen, renderable) -> None:
        """Open without a full repaint when no update was actually withheld."""
        if any(self._history_paint_withheld.values()):
            self._release_history_paints()
            return
        self._clear_history_paint_state()
        super()._display(screen, renderable)

    def _release_history_paints(self, *, refresh: bool = False) -> None:
        """Subsume every withheld delta in one current full-screen repaint."""
        if not self._history_paint_pending:
            return
        self._clear_history_paint_state()
        if self._shutting_down:
            return
        if not self._screen_stack:
            return
        screen = self._screen_stack[-1]
        self._history_paint_releasing = True
        try:
            if refresh:
                # A virtual-size watcher can shift scroll_y after the map was
                # arranged. At the hard bound we cannot wait for another delta,
                # so arrange once more and suppress its recursive display.
                self._history_paint_suppress = True
                try:
                    screen._refresh_layout(scroll=True)
                finally:
                    self._history_paint_suppress = False
            update = screen._compositor.render_update(
                full=True, screen_stack=self._background_screens
            )
            # Dispatch through self._display so test drivers and hooks see the
            # same full update that reaches the terminal.
            self._display(screen, update)
        finally:
            self._history_paint_suppress = False
            self._history_paint_releasing = False

    def _gc_busy(self) -> bool:
        """True while a collection would interrupt active work."""
        player = self._inline_player
        audio = self._audio_player
        return (
            self._modal_depth > 0
            or self._sending
            or self._transferring
            or self._refreshing
            or self._loading_messages
            or self._auto_refresh_running
            or bool(self._history_loading)
            or (player is not None and not player.stopped and not player.paused)
            or (audio is not None and not audio.stopped and not audio.paused)
        )

    def _gc_mark_dirty(self) -> None:
        """Mark the heap dirty and arm the one-shot idle collect timer."""
        if self._shutting_down:
            return
        if gc_tune.mark_dirty():
            self._gc_arm()

    def _gc_note_widget_churn(self, n: int = 1) -> None:
        """Count mounted/removed message widgets; arm the timer at 50+."""
        if self._shutting_down:
            return
        if gc_tune.note_widget_churn(n):
            self._gc_arm()

    def _gc_arm(self) -> None:
        """Arm a one-shot timer for the idle collect; never ticks forever."""
        if self._gc_dirty_timer is None and not self._shutting_down:
            self._gc_dirty_timer = self.set_timer(1.0, self._gc_on_dirty_timer)

    def _gc_on_dirty_timer(self) -> None:
        """One-shot idle collect; a busy or still-active app retries later."""
        self._gc_dirty_timer = None
        if self._shutting_down:
            return
        if gc_tune.maybe_collect(busy=self._gc_busy()):
            return  # collected; the dirty flag is cleared
        if gc_tune.is_dirty():
            self._gc_arm()  # busy or not yet idle; retry later

    async def on_unmount(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        self._ui_ready = False

        # No callback may outlive the widgets. Stop the complete registry,
        # not only the timers which happen to have named attributes here.
        for timer in list(self._timers):
            timer.stop()
        self._timers.clear()
        for name in (
            "_refresh_timer",
            "_gc_dirty_timer",
            "_malloc_trim_timer",
            "_window_trim_timer",
            "_media_box_timer",
            "_media_size_flush_timer",
            "_media_cull_timer",
            "_media_cull_max_timer",
            "_sixel_settle_timer",
            "_audio_timer",
            "_win_ctrl_v_timer",
        ):
            setattr(self, name, None)
        self._sixel_fast_scroll = False
        _SIXEL_BAND_CACHE.clear()
        _SIXEL_PENDING_WAITERS.clear()
        _HALFCELL_STYLE_CACHE.clear()
        self._clear_history_paint_state()
        self.workers.cancel_all()
        self._image_prepare_workers.clear()
        self._media_decode_workers.clear()
        self._staging.clear_all()
        self._thumbnail_workers.clear()
        if self._malloc_trim_task is not None:
            self._malloc_trim_task.cancel()
            self._malloc_trim_task = None
        self._stop_inline(restore=False)
        self._stop_audio(restore=False)
        self._stop_native_mpv()
        self._stop_win_gdi_player()
        self._conversation_generation += 1
        self._message_generation += 1
        self._send_generation += 1
        self._transfer_generation += 1
        self._modal_generation += 1
        gc_tune.restore()

        try:
            await asyncio.wait_for(self._flush_media_size_cache(), timeout=0.5)
        except (OSError, asyncio.TimeoutError):
            # The size cache is only an optimization; quitting must not wait
            # for a slow filesystem or a flush which was already in progress.
            pass
        async with self._backend_lock:
            if self._close_started:
                return
            self._close_started = True
            try:
                await self.backend.close()
            except Exception as exc:
                self.close_error = exc

    def on_resize(self, event: events.Resize) -> None:
        self._width = event.size.width
        if self._ui_ready:
            self._apply_responsive()
            self.call_after_refresh(self._apply_responsive)  # self.size is still the old one here
            player = self._inline_player
            if player is not None and not player.stopped:
                self._inline_resize_generation += 1
                generation = self._inline_resize_generation
                self.call_after_refresh(
                    self._restart_inline_after_resize,
                    player,
                    player.position(),
                    player.paused,
                    generation,
                )
            self._schedule_media_cull()

    def _apply_responsive(self) -> None:
        self.screen.set_class(self._width < self.NARROW_WIDTH, "narrow")
        self.screen.set_class(self.size.height <= 18, "short")
        self.screen.set_class(self.size.height <= self.TIGHT_HEIGHT, "tight")
        self.screen.set_class(self._selected_id is not None, "chat-open")
        if self._selected_id is not None and self._staging.has_items(self._selected_id):
            self._sync_staging_strip(preserve_pin=False)
        self._update_shortcuts()

    async def on_key(self, event: events.Key) -> None:
        """App-level keys for when the message area or nothing has focus (F)."""
        if self._shutting_down or self._modal_depth:
            return
        focused = self.focused
        if self._selected_id is None:
            return
        if (
            event.key == "enter"
            and (focused is None or isinstance(focused, ConversationView | ComposerInput))
            and self._handle_composer_enter_key(event)
        ):
            return
        on_message_area = isinstance(focused, ConversationView)
        on_nothing = focused is None
        if not (on_message_area or on_nothing):
            return
        if event.key in _PASTE_KEYS:
            if self._handle_ctrl_v(event):
                return
        if self._message_cursor_id is not None:
            return
        if event.key == "up":
            event.stop()
            event.prevent_default()
            self._select_latest_message()
            self._mark_user_scroll_intent(check_selection=False)
        elif event.key == "down":
            # Down with nothing selected returns to the composer (draft kept).
            event.stop()
            event.prevent_default()
            self._save_draft()
            composer = self.query_one("#composer", Input)
            if not composer.disabled:
                composer.focus()
        elif (
            event.character is not None
            and event.character.isprintable()
            and event.character != "/"
        ):
            event.stop()
            event.prevent_default()
            composer = self.query_one("#composer", Input)
            if not composer.disabled:
                composer.focus()
                composer.insert_text_at_cursor(event.character)

    def _clear_selection_on_user_composer_focus(self) -> None:
        if (
            self._shutting_down
            or not self._ui_ready
            or self._modal_depth
            or not self._screen_stack
        ):
            return
        if self._message_cursor_id is not None:
            previous_cursor_id = self._message_cursor_id
            self._clear_message_selection()
            self._refresh_selection_render(previous_cursor_id)

    def action_focus_next(self) -> None:
        super().action_focus_next()
        if (
            self._screen_stack
            and not self._modal_depth
            and self.focused is not None
            and self.focused.id == "composer"
        ):
            self._clear_selection_on_user_composer_focus()

    def action_focus_previous(self) -> None:
        super().action_focus_previous()
        if (
            self._screen_stack
            and not self._modal_depth
            and self.focused is not None
            and self.focused.id == "composer"
        ):
            self._clear_selection_on_user_composer_focus()

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        if (
            self._shutting_down
            or not self._ui_ready
            or self._modal_depth
            or not self._screen_stack
        ):
            return
        self._update_shortcuts()

    def on_descendant_blur(self, event: events.DescendantBlur) -> None:
        if (
            self._shutting_down
            or not self._ui_ready
            or self._modal_depth
            or not self._screen_stack
        ):
            return
        self._update_shortcuts()

    def on_app_focus(self, event: events.AppFocus) -> None:
        self._app_focused = True
        if os.name == "nt":
            self._win_ctrl_v_down = is_windows_ctrl_v_pressed()

    def on_app_blur(self, event: events.AppBlur) -> None:
        self._app_focused = False
        self._win_ctrl_v_down = False

    def on_paste(self, event: events.Paste) -> None:
        if self._shutting_down or self._modal_depth or self._selected_id is None:
            return
        if not (isinstance(self.focused, ConversationView) or self.focused is None):
            return
        if self._handle_paste_event(event.text):
            event.stop()
            event.prevent_default()

    def _meta_ai_composer_hint(self) -> str:
        """The Meta AI hint for the composer, while the composer has the focus."""
        if (
            self._shutting_down
            or self._modal_depth
            or self._selected_id is None
            or not isinstance(self.focused, ComposerInput)
        ):
            return ""
        return meta_ai.composer_hint(self.query_one("#composer", Input).value)

    def _refresh_meta_ai_hint(self) -> None:
        """Re-render the shortcuts bar only when its Meta AI hint changed."""
        if self._meta_ai_composer_hint() == self._meta_ai_hint_state:
            return
        self._update_shortcuts()

    def _update_shortcuts(self) -> None:
        if not self._ui_ready or not self._screen_stack:
            return
        narrow = self._width < self.NARROW_WIDTH
        actions = "F2 emoji | F3 image | F4 file | F5 save"
        meta_ai_hint = self._meta_ai_composer_hint()
        self._meta_ai_hint_state = meta_ai_hint
        if meta_ai_hint:
            actions = f"{meta_ai_hint} | {actions}"
        focused = self.focused
        focused_id = focused.id if focused is not None else None
        pending = self._pending_new_message_count()
        end_key = "End" if isinstance(focused, ConversationView) else "Ctrl+End"
        new_hint = f"{end_key} {new_messages_label(pending)} | " if pending else ""
        message = self._message_for_cursor()
        if focused_id == "search":
            if self._selected_id is not None:
                value = f"Enter open match | Esc back | Ctrl+r refresh | Ctrl+q quit\n{actions}"
            else:
                value = f"Enter open match | Esc inbox | Ctrl+r refresh | Ctrl+q quit\n{actions} (open a chat first)"
        elif focused_id == "inbox":
            if self._selected_id is not None and not narrow:
                value = f"Enter open | / search | Ctrl+r refresh | Ctrl+q quit\n{actions} | Esc back"
            else:
                value = f"Enter open | / search | Ctrl+r refresh | Ctrl+q quit\n{actions} (open a chat first)"
        elif isinstance(focused, ConversationView) and self._message_cursor_id is not None and message is not None:
            media_hint = ""
            if (
                not message.attachment_id
                and not message.unsent
                and view_once_flow.photo_open_mode(message)
                == view_once_flow.MODE_AVAILABLE
            ):
                media_hint = " | o open once"
            if message.attachment_id and not message.unsent:
                kind = message.attachment_kind or "file"
                player = self._inline_player
                if (
                    player is not None
                    and player.matches(
                        str(self._selected_id or ""),
                        str(message.id),
                        self._cache_key_for(message),
                    )
                ):
                    action = "resume" if player.paused else "pause"
                    media_hint = f" | o {action} | Esc stop | f full screen"
                elif kind == "image":
                    media_hint = " | o open"
                elif kind == "video":
                    media_hint = " | o play inline | f full screen"
                else:
                    audio = self._audio_player
                    if (
                        audio is not None
                        and not audio.stopped
                        and audio.matches(
                            str(self._selected_id or ""),
                            str(message.id),
                            self._cache_key_for(message),
                        )
                    ):
                        action = "resume" if audio.paused else "pause"
                        media_hint = f" | o {action} | Esc stop"
                    elif kind == "audio":
                        media_hint = " | o play"
            # Extra navigation hints go on the second line so the first
            # line keeps its old width and never wraps into an extra row
            # (a taller shortcuts bar would squeeze the conversation view).
            extra_hint = ""
            entries = self._compute_widget_keys(self._current_messages)
            units = compute_media_groups(entries)
            selected = self._selected_entry(entries, units)
            if selected is not None and len(units[selected[0]]) > 1:
                extra_hint = "Left/Right photos | "
            audio = self._audio_player
            if (
                audio is not None
                and not audio.stopped
                and audio.matches(
                    str(self._selected_id or ""),
                    str(message.id),
                    self._cache_key_for(message),
                )
            ):
                extra_hint = "Left/Right seek | "
            player = self._inline_player
            if (
                player is not None
                and not player.stopped
                and player.seekable
                and player.matches(
                    str(self._selected_id or ""),
                    str(message.id),
                    self._cache_key_for(message),
                )
            ):
                extra_hint = "Left/Right seek | "
            # The media hint also lives on the second line: the first line
            # keeps a constant width so the shortcuts bar never wraps into
            # an extra row and squeezes the conversation view when playback
            # starts, pauses or stops.
            second_line = ""
            if media_hint:
                second_line = media_hint.removeprefix(" | ") + " | "
            if message.reply_to is not None and message.reply_to.id:
                second_line += "g original | "
            value = (
                f"Up/Down select | {new_hint}c copy | r reply | e react"
                " | u unsend (own only) | Enter/Esc composer\n"
                f"{second_line}{extra_hint}Ctrl+r refresh | Ctrl+q quit"
            )
        elif (isinstance(focused, ConversationView) or focused is None) and self._selected_id is not None:
            if narrow:
                value = f"{actions}\n{new_hint}Up select message | Down composer | Esc inbox | Ctrl+r refresh | Ctrl+q quit"
            else:
                value = f"{actions} | {new_hint}Up select message | Down composer | Esc back\n/ search | Ctrl+r refresh | Ctrl+q quit"
        elif self._selected_id is not None and self._staging.has_items(self._selected_id):
            view_once_hint = ""
            conversation = self._conversation_for(self._selected_id)
            if conversation is not None and conversation.encrypted and any(
                item.view_once_eligible
                for item in self._staging.items(self._selected_id)
            ):
                view_once_hint = " | F6 view once"
            paste_hint = "Ctrl+v/Alt+v paste" if os.name == "nt" else "Ctrl+v paste"
            meta_ai_lead = f"{meta_ai_hint} | " if meta_ai_hint else ""
            value = (
                f"{meta_ai_lead}Enter send{view_once_hint} | Backspace on empty "
                "box removes last | Esc clear\n"
                f"Up select message | {paste_hint} | Ctrl+r refresh | Ctrl+q quit"
            )
        elif self._reply_target is not None:
            value = (
                f"{actions} | Enter send reply | Esc cancel reply\n"
                "Up select message | Ctrl+r refresh | Ctrl+q quit"
            )
        elif narrow and self._selected_id is not None:
            value = (
                f"{actions}\n{new_hint}Enter send | Up select message | Esc inbox | "
                "Ctrl+r refresh | Ctrl+q quit"
            )
        elif narrow:
            value = (
                f"Enter open | / search | Ctrl+r refresh | Ctrl+q quit\n"
                f"{actions} (open a chat first)"
            )
        elif focused_id == "composer" and self._selected_id is not None:
            paste_part = "Ctrl+v/Alt+v paste | " if os.name == "nt" else ""
            value = (
                f"{actions} | Enter send | Up select message | Esc back\n"
                f"{new_hint}{paste_part}Ctrl+r refresh | Ctrl+q quit"
            )
        elif self._selected_id is not None:
            value = (
                f"{actions} | Enter send | Up select message | Esc back\n"
                f"{new_hint}/ search | Ctrl+r refresh | Ctrl+q quit"
            )
        else:
            value = (
                f"Enter open | / search | Ctrl+r refresh | Ctrl+q quit\n"
                f"{actions} (open a chat first)"
            )
        self._update_static_text(self.query_one("#shortcuts", Static), Text(value))

    # -- staging strip & clipboard paste ------------------------------------

    def _sync_staging_strip(self, *, preserve_pin: bool = True) -> None:
        if not self._ui_ready or self._shutting_down:
            return
        view = self._mounted_conversation()
        was_pinned = bool(
            preserve_pin
            and view is not None
            and not self._selection_owns_scroll()
            and (view.is_pinned or view.scroll_offset.y >= max(0, view.max_scroll_y))
        )
        strip = self.query_one("#staging-strip", StagingStrip)
        items = self._staging.items(self._selected_id)
        self.screen.set_class(self.size.height <= 18, "short")
        self.screen.set_class(bool(items), "has-staged")
        compact = self.size.height <= 18
        narrow = self._width < self.NARROW_WIDTH
        changed = strip.sync(
            items,
            image_widget_cls=ImageWidget,
            on_remove=self._on_staged_remove_clicked,
            on_cycle_view_once=self._on_staged_view_once_clicked,
            compact=compact,
            narrow=narrow,
            encrypted=self._view_once_chat_encrypted(),
            summary_budget=min(40, max(12, self._width - 4)),
        )
        if changed and was_pinned and self._selected_id is not None:
            self.call_after_refresh(self._scroll_to_end, self._selected_id)
        self._update_shortcuts()

    def _schedule_staged_thumbnail(self, thread_id: str, item: StagedAttachment) -> None:
        if not item.has_thumbnail or item.thumbnail is not None or self._shutting_down:
            return
        self._thumbnail_workers[item.item_id] = self.run_worker(
            self._load_staged_thumbnail(thread_id, item.item_id, item.path),
            name=f"m-tui-staged-thumb-{item.item_id}",
            exclusive=False,
            exit_on_error=False,
        )

    async def _load_staged_thumbnail(self, thread_id: str, item_id: int, path: Path) -> None:
        try:
            async with self._decode_slots:
                image = await run_off_ui(load_thumbnail_image, path)
            if self._shutting_down:
                if image is not None:
                    try:
                        image.close()
                    except Exception:
                        pass
                return
            stored = self._staging.set_thumbnail(thread_id, item_id, image)
            if stored and self._ui_ready and self._selected_id == thread_id:
                try:
                    self.query_one("#staging-strip", StagingStrip).update_item_thumbnail(item_id, image)
                except NoMatches:
                    pass
        finally:
            self._thumbnail_workers.pop(item_id, None)

    def _poll_windows_ctrl_v(self) -> None:
        """Catch Ctrl+V on Windows Terminal when clipboard has an image/file.

        Windows Terminal binds Ctrl+V to User.paste, which only pastes
        CF_UNICODETEXT and silently swallows Ctrl+V when the clipboard holds
        only a screenshot (PrtSc / Win+Shift+S), copied image, or Explorer
        files.  Only triggers while this terminal tab has focus.
        """
        if self._shutting_down:
            return
        pressed = is_windows_ctrl_v_pressed()
        was_pressed = self._win_ctrl_v_down
        self._win_ctrl_v_down = pressed
        if not pressed or was_pressed:
            return
        if (
            not self._app_focused
            or self._modal_depth
            or self._selected_id is None
            or self._clipboard_reading
        ):
            return
        focused = self.focused
        if focused is not None and not isinstance(
            focused, (ComposerInput, ConversationView)
        ):
            return
        if not is_windows_terminal_foreground():
            return
        if not windows_clipboard_has_non_text_media():
            return
        marked_at = self._last_paste_handled_at
        thread_id = self._selected_id
        self.set_timer(
            0.045,
            lambda: self._complete_windows_ctrl_v_fallback(thread_id, marked_at),
        )

    def _complete_windows_ctrl_v_fallback(
        self, thread_id: str, marked_at: float
    ) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._selected_id != thread_id
            or self._last_paste_handled_at != marked_at
        ):
            return
        self._start_clipboard_paste(prefer_image=True)

    def _start_clipboard_paste(self, *, prefer_image: bool = False) -> None:
        if self._shutting_down or self._modal_depth or self._selected_id is None:
            return
        self._last_paste_handled_at = time.monotonic()
        if self._sending or self._transferring:
            self._set_status(
                "A send or transfer is already in progress; your draft is safe.",
                tone="busy", priority=1, force=True,
            )
            return
        if self._clipboard_reading:
            return
        thread_id = self._selected_id
        self._clipboard_generation += 1
        gen = self._clipboard_generation
        self._clipboard_reading = True
        self.run_worker(
            self._read_and_apply_clipboard(
                thread_id, gen, prefer_image=prefer_image
            ),
            name="m-tui-clipboard-read",
            exclusive=False,
            exit_on_error=False,
        )

    def _handle_ctrl_v(self, event: events.Key) -> bool:
        if self._shutting_down or self._modal_depth or self._selected_id is None:
            return False
        event.stop()
        event.prevent_default()
        prefer_image = event.key in {"alt+v", "alt+shift+v", "alt+shift+V"}
        self._start_clipboard_paste(prefer_image=prefer_image)
        return True

    async def _read_and_apply_clipboard(
        self, thread_id: str, generation: int, *, prefer_image: bool = False
    ) -> None:
        try:
            result = await run_off_ui(
                read_clipboard,
                runner=self._clipboard_runner,
                environ=self._clipboard_environ,
                which=self._clipboard_which,
                prefer_image=prefer_image,
            )
        finally:
            self._clipboard_reading = False
        if (
            self._shutting_down
            or self._modal_depth
            or self._selected_id != thread_id
            or generation != self._clipboard_generation
            or self._sending
            or self._transferring
        ):
            return
        if result.kind == "files":
            self._stage_paths_for_thread(thread_id, list(result.paths))
        elif result.kind == "image":
            item, error = self._staging.stage_clipboard_image(
                thread_id, result.image_bytes, result.mime_type
            )
            if error is not None:
                self._set_status(error, tone="error", priority=2, force=True)
            elif item is not None:
                composer = self.query_one("#composer", Input)
                if not composer.disabled:
                    composer.focus()
                self._sync_staging_strip(preserve_pin=True)
                self._schedule_staged_thumbnail(thread_id, item)
                self._set_status(
                    f"Staged {item.display_name} ({format_size(item.size_bytes)}).",
                    tone="ok", priority=2, force=True,
                )
        elif result.kind == "text":
            self._insert_clipboard_text(result.text)
        elif result.kind == "unavailable":
            composer = self.query_one("#composer", Input)
            if not composer.disabled and self.clipboard:
                self._insert_clipboard_text(self.clipboard)
        elif result.kind == "error":
            self._set_status(result.error, tone="error", priority=2, force=True)
        elif result.kind == "empty":
            self._set_status("Clipboard is empty.", priority=1, force=True)

    def _insert_clipboard_text(self, text: str) -> None:
        """Ctrl+V with text on the clipboard: insert it, joining lines."""
        if self._insert_pasted_text(text):
            return
        composer = self.query_one("#composer", Input)
        if composer.disabled:
            return
        if self.focused is not composer:
            composer.focus()
        lines = text.splitlines()
        line = lines[0] if lines else ""
        if line:
            selection = composer.selection
            if selection.is_empty:
                composer.insert_text_at_cursor(line)
            else:
                composer.replace(line, *selection)
            self._save_draft()

    def _insert_pasted_text(self, text: str) -> bool:
        """Fold a multi-line paste into the composer; False when single-line."""
        joined, line_count = _join_pasted_lines(text)
        if not joined or len(text.splitlines()) <= 1:
            return False
        composer = self.query_one("#composer", Input)
        if composer.disabled:
            return False
        if self.focused is not composer:
            composer.focus()
        selection = composer.selection
        if selection.is_empty:
            composer.insert_text_at_cursor(joined)
        else:
            composer.replace(joined, *selection)
        self._save_draft()
        if line_count > 1:
            self._set_status(
                f"Joined {line_count} lines into one message.",
                priority=1, force=True,
            )
        return True

    def _handle_paste_event(self, text: str) -> bool:
        if self._shutting_down or self._modal_depth or self._selected_id is None:
            return False
        self._last_paste_handled_at = time.monotonic()
        if os.name == "nt" and not text.strip():
            has_injected = (
                self._clipboard_runner is not None
                or self._clipboard_environ is not None
                or self._clipboard_which is not None
            )
            if (not text and has_injected) or (
                not has_injected and windows_clipboard_has_image()
            ):
                self._start_clipboard_paste(prefer_image=True)
                return True
        paths = parse_pasted_file_paths(text)
        if paths:
            if self._sending or self._transferring:
                self._set_status(
                    "A send or transfer is already in progress; your draft is safe.",
                    tone="busy", priority=1, force=True,
                )
                return True
            self._stage_paths_for_thread(self._selected_id, paths)
            return True
        # Not all paths: a multi-line paste becomes one joined message
        # instead of losing every line but the first.
        return self._insert_pasted_text(text)

    def _stage_paths_for_thread(self, thread_id: str, paths: list[Path]) -> None:
        added, refusals = self._staging.stage_paths(thread_id, paths)
        if added:
            composer = self.query_one("#composer", Input)
            if not composer.disabled:
                composer.focus()
            self._sync_staging_strip(preserve_pin=True)
            for item in added:
                self._schedule_staged_thumbnail(thread_id, item)
        if added and refusals:
            self._set_status(
                f"Staged {len(added)} item(s); refused: {'; '.join(refusals)}",
                tone="error", priority=2, force=True,
            )
        elif refusals:
            self._set_status("; ".join(refusals), tone="error", priority=2, force=True)
        elif added:
            total = len(self._staging.items(thread_id))
            if len(added) == 1 and total == 1:
                msg = f"Staged {added[0].display_name} ({format_size(added[0].size_bytes)})."
            else:
                msg = f"Staged {len(added)} item(s) ({total} total)."
            self._set_status(msg, tone="ok", priority=2, force=True)

    def _handle_composer_empty_backspace(self, event: events.Key) -> bool:
        if (
            self._shutting_down
            or self._modal_depth
            or self._sending
            or self._transferring
            or self._selected_id is None
        ):
            return False
        removed = self._staging.pop_last(self._selected_id)
        if removed is None:
            return False
        event.stop()
        event.prevent_default()
        self._sync_staging_strip(preserve_pin=False)
        self._set_status(
            f"Removed {removed.display_name} from staging.",
            priority=1, force=True,
        )
        return True

    def _handle_composer_tab(self, event: events.Key) -> bool:
        """Tab completes a leading ``@Meta AI`` mention; it never sends."""
        if (
            self._shutting_down
            or self._modal_depth
            or self._sending
            or self._transferring
            or self._selected_id is None
        ):
            return False
        composer = self.query_one("#composer", Input)
        if composer.disabled:
            return False
        completed = meta_ai.completion(composer.value)
        if not completed:
            return False
        event.stop()
        event.prevent_default()
        self._set_composer_value(completed)
        composer.cursor_position = len(completed)
        self._drafts[self._selected_id] = completed
        self._refresh_meta_ai_hint()
        return True

    def _on_staged_remove_clicked(self, item_id: int) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._sending
            or self._transferring
            or self._selected_id is None
        ):
            return
        removed = self._staging.remove_item(self._selected_id, item_id)
        if removed is None:
            return
        self._sync_staging_strip(preserve_pin=False)
        self._set_status(
            f"Removed {removed.display_name} from staging.",
            priority=1, force=True,
        )
        composer = self.query_one("#composer", Input)
        if not composer.disabled:
            composer.focus()

    def _view_once_chat_encrypted(self, thread_id: str | None = None) -> bool:
        """True when that chat is encrypted: view once works only there."""
        if thread_id is None:
            thread_id = self._selected_id
        conversation = self._conversation_for(thread_id)
        return conversation is not None and conversation.encrypted

    def _view_once_refusal(self, thread_id: str | None) -> str | None:
        """Return the refusal status for view-once changes, or None if allowed."""
        items = self._staging.items(thread_id)
        if not items:
            return (
                "F6 changes staged photos/videos before sending. "
                "Paste or use F3/F4."
            )
        if not any(item.view_once_eligible for item in items):
            return "View once works for JPEG, PNG, WebP and MP4 only."
        if not self._view_once_chat_encrypted(thread_id):
            return "View once works only in encrypted chats."
        return None

    def action_cycle_view_once(self) -> None:
        """F6: cycle every eligible staged item to the next view-once mode."""
        if self._shutting_down or self._modal_depth or self._sending or self._transferring:
            return
        thread_id = self._selected_id
        refusal = self._view_once_refusal(thread_id)
        if refusal is not None:
            self._set_status(refusal, tone="error", priority=2, force=True)
            return
        eligible = [
            item
            for item in self._staging.items(thread_id)
            if item.view_once_eligible
        ]
        mode = next_view_once_mode(eligible[-1].view_once)
        for item in eligible:
            self._staging.set_view_once_mode(thread_id, item.item_id, mode)
        self._sync_staging_strip(preserve_pin=False)

    def _on_staged_view_once_clicked(self, item_id: int) -> None:
        """Click on a chip's view label: cycle that one item's mode."""
        if (
            self._shutting_down
            or self._modal_depth
            or self._sending
            or self._transferring
            or self._selected_id is None
        ):
            return
        thread_id = self._selected_id
        item = self._staging.get_item(thread_id, item_id)
        if item is None or not item.view_once_eligible:
            return
        refusal = self._view_once_refusal(thread_id)
        if refusal is not None:
            self._set_status(refusal, tone="error", priority=2, force=True)
            return
        self._staging.set_view_once_mode(
            thread_id, item_id, next_view_once_mode(item.view_once)
        )
        self._sync_staging_strip(preserve_pin=False)

    def _set_status(
        self,
        message: str,
        *,
        tone: str = "info",
        priority: int = 0,
        force: bool = False,
    ) -> None:
        if not self._ui_ready:
            return
        if not force and priority < self._status_priority:
            return
        self._status_priority = priority
        status = self.query_one("#status", Static)
        self._update_static_text(status, Text(message))
        for class_name, enabled in (
            ("busy", tone == "busy"),
            ("ok", tone == "ok"),
            ("error", tone == "error"),
        ):
            if status.has_class(class_name) != enabled:
                status.set_class(enabled, class_name)

    @staticmethod
    def _exception_text(exc: Exception) -> str:
        return str(exc) or exc.__class__.__name__

    async def _ensure_started_locked(self) -> None:
        if not self._started:
            await self.backend.start()
            self._started = True

    def _filtered_conversations(self) -> list[Conversation]:
        query = self.query_one("#search", Input).value.strip().casefold()
        if not query:
            return list(self._conversations)
        return [
            c for c in self._conversations
            if query in " ".join((str(c.id), str(c.title), str(c.preview))).casefold()
        ]

    @staticmethod
    def _update_static_text(
        widget: Static, text: Text, *, layout: bool = True, force: bool = False
    ) -> None:
        """Update a Static only when its plain text or styling actually changed."""
        old = widget.content
        if not force and isinstance(old, Text):
            if (
                old.plain == text.plain
                and old.spans == text.spans
                and old.style == text.style
            ):
                return
        elif not force and str(old) == text.plain and not text.spans and not text.style:
            return
        widget.update(text, layout=layout)

    def _inbox_anchor(self, inbox: ListView) -> tuple[str | None, int]:
        """Return the top visible conversation and its row within the viewport."""
        scroll_y = inbox.scroll_offset.y
        if scroll_y <= 0:
            return None, 0
        for item in inbox.children:
            if not isinstance(item, ConversationItem):
                continue
            region = item.virtual_region
            if region.bottom > scroll_y:
                return item.conversation_id, region.y - scroll_y
        return None, 0

    async def _rebuild_inbox(self, *, reset_highlight: bool = False) -> None:
        if not self._ui_ready or self._shutting_down:
            return
        inbox = self.query_one("#inbox", InboxListView)
        async with self._inbox_lock:
            if not self._ui_ready or self._shutting_down:
                return
            filtered = self._filtered_conversations()
            desired_ids = [str(conversation.id) for conversation in filtered]
            old_items = list(inbox.children)
            if all(isinstance(item, ConversationItem) for item in old_items):
                old_rows = list(old_items)
            else:
                old_rows = []
            old_ids = [item.conversation_id for item in old_rows]
            # While searching, the highlight is the search's own cursor, so a
            # refresh that reorders the inbox keeps it on the same chat.
            searching = self._search_focused()
            previous_id = (
                self._highlighted_id if searching else self._selected_id
            ) or self._highlighted_id
            if reset_highlight:
                previous_id = None
            expected_index = next(
                (p for p, conversation_id in enumerate(desired_ids) if conversation_id == previous_id),
                None,
            )
            if expected_index is None and filtered:
                expected_index = 0
            expected_highlight = (
                desired_ids[expected_index] if expected_index is not None else None
            )
            highlight_ok = (
                inbox.index == expected_index
                and self._highlighted_id == expected_highlight
                and [item.conversation_id for item in old_rows if item.highlighted]
                == ([expected_highlight] if expected_highlight is not None else [])
            )
            if (
                len(old_rows) == len(old_items) == len(filtered)
                and old_ids == desired_ids
                and highlight_ok
                and all(
                    item.title_text == str(conversation.title)
                    and item.preview_text == preview_text(str(conversation.preview))
                    for item, conversation in zip(old_rows, filtered)
                )
            ):
                self._visible_conversations = filtered
                self._update_static_text(
                    self.query_one("#inbox-count", Static),
                    Text(f"{len(filtered)}/{len(self._conversations)}"),
                    layout=False,
                )
                return

            had_focus = inbox.has_focus
            scroll_offset = inbox.scroll_offset
            anchor_id, anchor_offset = self._inbox_anchor(inbox)
            order_changed = old_ids != desired_ids or len(old_rows) != len(old_items)
            old_by_id = {item.conversation_id: item for item in old_rows}
            reusable = (
                bool(old_rows)
                and len(old_by_id) == len(old_rows)
                and len(set(desired_ids)) == len(desired_ids)
                and any(conversation_id in old_by_id for conversation_id in desired_ids)
            )

            inbox._highlight_suspensions += 1
            try:
                if not reusable:
                    if old_items:
                        await inbox.remove_children(old_items)
                    current = [ConversationItem(conversation) for conversation in filtered]
                    if current:
                        await inbox.extend(current)
                else:
                    current = list(old_rows)
                    for position, conversation in enumerate(filtered):
                        conversation_id = str(conversation.id)
                        if (
                            position < len(current)
                            and current[position].conversation_id == conversation_id
                        ):
                            item = current[position]
                        else:
                            item = old_by_id.get(conversation_id)
                            if item is not None:
                                old_position = current.index(item)
                                inbox.move_child(item, before=current[position])
                                current.pop(old_position)
                                current.insert(position, item)
                            else:
                                item = ConversationItem(conversation)
                                if position < len(current):
                                    await inbox.mount(item, before=current[position])
                                else:
                                    await inbox.mount(item)
                                current.insert(position, item)
                        item.update_conversation(conversation)
                    removals = current[len(filtered):]
                    if removals:
                        await inbox.remove_children(removals)
                    current = current[:len(filtered)]

                self._visible_conversations = filtered
                index = expected_index
                inbox.index = index
                self._highlighted_id = (
                    str(filtered[index].id) if index is not None else None
                )
                for position, item in enumerate(current):
                    highlighted = position == index
                    if item.highlighted != highlighted:
                        item.highlighted = highlighted
            finally:
                inbox._highlight_suspensions -= 1

            self._update_static_text(
                self.query_one("#inbox-count", Static),
                Text(f"{len(filtered)}/{len(self._conversations)}"),
                layout=False,
            )
            if had_focus and self.focused is None:
                inbox.focus()
            if order_changed and (anchor_id is not None or scroll_offset.y > 0):
                self.call_after_refresh(
                    self._restore_inbox_scroll,
                    inbox,
                    scroll_offset,
                    anchor_id,
                    anchor_offset,
                )

    def _restore_inbox_scroll(
        self,
        inbox: ListView,
        offset: Offset,
        anchor_id: str | None = None,
        anchor_offset: int = 0,
    ) -> None:
        if self._shutting_down or not self._ui_ready:
            return
        y = offset.y
        if anchor_id is not None:
            anchor = next(
                (
                    item
                    for item in inbox.children
                    if isinstance(item, ConversationItem)
                    and item.conversation_id == anchor_id
                ),
                None,
            )
            if anchor is not None:
                y = anchor.virtual_region.y - anchor_offset
        y = min(max(0, y), max(0, inbox.max_scroll_y))
        if y != inbox.scroll_offset.y or offset.x != inbox.scroll_offset.x:
            inbox.scroll_to(
                x=offset.x, y=y, animate=False, immediate=True, release_anchor=False
            )

    def _save_draft(self) -> None:
        """Park the open chat's draft text, cursor and reply target."""
        if not self._ui_ready or self._selected_id is None:
            return
        composer = self.query_one("#composer", Input)
        value = composer.value
        if value:
            self._drafts[self._selected_id] = value
            self._draft_cursors[self._selected_id] = composer.cursor_position
        else:
            self._drafts.pop(self._selected_id, None)
            self._draft_cursors.pop(self._selected_id, None)
        if self._reply_target is not None and self._reply_target[0] == self._selected_id:
            self._reply_drafts[self._selected_id] = self._reply_target
        else:
            self._reply_drafts.pop(self._selected_id, None)

    def _set_composer_value(self, value: str) -> None:
        composer = self.query_one("#composer", Input)
        if composer.value == value:
            return
        self._pending_composer_values.append(value)
        composer.value = value

    def _reply_quote_text(self, reply_to: ReplyTo, prefix: str = "Reply to") -> str:
        """The one place that builds reply quote text: 'prefix sender: rows'."""
        sender = str(reply_to.sender)
        targets = self._reply_targets.get(str(reply_to.id)) if reply_to.id else None
        if not targets:
            # Not loaded (or an old payload without an id): the stored preview.
            rows = reply_quote_rows(str(reply_to.text), sender=sender)
            return quote_text(prefix, sender, rows)
        target = targets[0]
        if sender == "Unknown":
            sender = str(target.sender)
        kinds = tuple(
            str(item.attachment_kind or "file")
            for item in targets
            if item.attachment_id
        )
        rows = reply_quote_rows(
            view_once_flow.display_text(target),
            sender=sender,
            kinds=kinds,
            complete=True,
            unsent=any(item.unsent for item in targets),
        )
        return quote_text(prefix, sender, rows)

    def _update_reply_bar(self) -> None:
        if not self._ui_ready:
            return
        bar = self.query_one("#reply-bar", Static)
        target = self._reply_target
        if target is None:
            bar.set_class(False, "visible")
            self._update_static_text(bar, Text(""))
        else:
            _, _, reply_to = target
            bar.set_class(True, "visible")
            self._update_static_text(
                bar,
                Text(self._reply_quote_text(reply_to, "Replying to")),
            )
        self._update_shortcuts()

    def _clear_reply_target(self) -> None:
        self._reply_target = None
        if self._selected_id is not None:
            self._reply_drafts.pop(self._selected_id, None)
        self._update_reply_bar()

    def _restore_reply_draft(self) -> None:
        """Bring back the open chat's saved reply target after a switch."""
        thread_id = self._selected_id
        self._reply_target = (
            self._reply_drafts.get(thread_id) if thread_id is not None else None
        )
        self._update_reply_bar()

    def _validate_reply_target(self, thread_id: str, messages: list[Message]) -> None:
        """Drop a reply target whose message was unsent in the meantime."""
        target = self._reply_target
        if target is None or target[0] != thread_id:
            return
        message_id = target[1]
        if not any(message.id == message_id and message.unsent for message in messages):
            return
        self._reply_target = None
        self._reply_drafts.pop(thread_id, None)
        self._update_reply_bar()
        self._set_status(
            "The message was unsent; the reply target was dropped. Draft kept.",
            priority=2, force=True,
        )

    def _clear_message_selection(self) -> None:
        self._message_cursor_id = None
        self._message_cursor_thread_id = None

    def _capture_selection_scroll_anchor(
        self,
    ) -> tuple[MessageWidget, Region, Size, Size, int] | None:
        """Capture row and layout geometry for a user-scroll visibility check."""
        if (
            self._shutting_down
            or self._modal_depth
            or not self._selection_owns_scroll()
        ):
            return None
        view = self._mounted_conversation()
        if view is None:
            return None
        entries = self._compute_widget_keys(self._current_messages)
        units = compute_media_groups(entries)
        selected = self._selected_entry(entries, units)
        if selected is None:
            return None
        widget = self._message_widgets.get(entries[selected[1]][1])
        if widget is None or not widget.is_attached:
            return None
        viewport = (
            view.scrollable_content_region.height
            or view.content_region.height
            or view.size.height
        )
        return (
            widget,
            self._view_region(widget),
            view.size,
            view.virtual_size,
            viewport,
        )

    def _clear_selection_after_user_scroll(self, anchor) -> None:
        """Clear a row made completely invisible by the gesture alone."""
        if self._shutting_down or self._modal_depth:
            return
        widget, region, size, virtual_size, viewport = anchor
        view = self._mounted_conversation()
        if (
            view is None
            or not widget.is_attached
            or not self._selection_owns_scroll()
            or view.size != size
            or view.virtual_size != virtual_size
            or self._view_region(widget) != region
            or viewport <= 0
            or region.height <= 0
        ):
            return
        scroll_y = view.scroll_offset.y
        if region.bottom > scroll_y and region.y < scroll_y + viewport:
            return
        previous_cursor_id = self._message_cursor_id
        self._clear_message_selection()
        self._refresh_selection_render(previous_cursor_id)
        self._set_status("Selection cleared; Up selects a message.", priority=1, force=True)

    def _selectable_message_ids(self) -> list[str]:
        return list(dict.fromkeys(m.id for m in self._current_messages if m.id))

    def _message_for_cursor(self) -> Message | None:
        if (
            self._selected_id is None
            or self._message_cursor_id is None
            or self._message_cursor_thread_id != self._selected_id
        ):
            return None
        album_index = self._album_cursor.get(self._message_cursor_id, 0)
        fallback: Message | None = None
        index = 0
        for message in self._current_messages:
            if message.id != self._message_cursor_id:
                continue
            if fallback is None:
                fallback = message
            if index == album_index:
                return message
            index += 1
        return fallback

    def _selection_owns_scroll(self) -> bool:
        """True while message-selection mode owns the scroll position.

        While a message or tile is selected, automatic scroll-to-end (from
        culling passes or re-renders) must not move the view: it would undo
        the explicit selection scroll and cut the selected tile off.
        """
        return (
            self._selected_id is not None
            and self._message_cursor_id is not None
            and self._message_cursor_thread_id == self._selected_id
        )

    # -- media helpers -----------------------------------------------------

    def _cache_key_for(self, message: Message) -> str:
        return media_cache_key(str(self._selected_id or ""), str(message.attachment_id))

    async def _initialize_media_size_cache(self) -> None:
        """Load learned upright sizes off-thread before they are needed."""
        try:
            sizes = await run_off_ui(self._media_size_cache.load)
        except Exception:
            sizes = {}
        if self._shutting_down:
            return
        self._media_size_cache_loaded = True
        self._media_learned_sizes.update(sizes)
        thread_id = self._selected_id
        if (
            not sizes
            or thread_id is None
            or self._rendered_thread_id != thread_id
        ):
            return
        view = self._mounted_conversation()
        if view is None:
            return
        if not view.is_pinned:
            self._capture_history_hold(thread_id)
        self._mark_history_paint_pending(thread_id)
        self._render_messages(
            thread_id,
            self._current_messages,
            preserve_scroll=True,
            force=True,
        )

    def _schedule_media_size_flush(self) -> None:
        if self._shutting_down or self._media_size_flush_timer is not None:
            return
        self._media_size_flush_timer = self.set_timer(
            0.75, self._media_size_flush_fired
        )

    def _media_size_flush_fired(self) -> None:
        self._media_size_flush_timer = None
        if self._shutting_down:
            return
        if self._media_size_flush_running:
            self._media_size_flush_timer = self.set_timer(
                0.1, self._media_size_flush_fired
            )
            return
        self._media_size_flush_running = True
        self.run_worker(
            self._flush_media_size_cache(),
            name="m-tui-media-size-flush",
            exclusive=False,
            exit_on_error=False,
        )

    async def _flush_media_size_cache(self) -> None:
        try:
            async with self._media_size_flush_lock:
                await run_off_ui(self._media_size_cache.flush)
        except OSError:
            # A cache directory can disappear or become read-only; sizes are
            # only an optimization and must never break the messenger.
            pass
        finally:
            self._media_size_flush_running = False

    def _learn_media_pixel_size(
        self, cache_key: str, pixel_size: tuple[int, int]
    ) -> bool:
        """Learn an upright source size and debounce its persistent write."""
        width, height = (int(v) for v in pixel_size)
        changed = self._media_size_cache.put(cache_key, width, height)
        self._media_learned_sizes.add(cache_key)
        if changed:
            self._schedule_media_size_flush()
        return changed

    def _media_pixel_size_for(
        self,
        message: Message,
        cache_key: str,
        media_image: object | None,
    ) -> tuple[int, int]:
        if cache_key in self._media_learned_sizes:
            learned = self._media_size_cache.get(cache_key)
            if learned is not None:
                return learned
        if message.attachment_width > 0 and message.attachment_height > 0:
            return message.attachment_width, message.attachment_height
        if isinstance(media_image, PILImage.Image):
            return media_image.size
        return UNKNOWN_MEDIA_PIXEL_SIZE

    def _media_available_width(self) -> int:
        try:
            view = self.query_one("#conversation", ConversationView)
            width = view.content_region.width or view.size.width or self._width or 60
        except Exception:
            width = self._width or 60
        # Two padding columns, the scrollbar and the selected-row accent border.
        return max(1, width - 4)

    def _media_box_for_widget(
        self,
        message: Message,
        widget_key: tuple[str, str, int],
        media_image: object | None,
        *,
        tile: bool = False,
        available: int | None = None,
    ) -> tuple[int, int]:
        """Reserve a box, or return the old box until correction is safe."""
        thread_id = str(self._selected_id or "")
        cache_key = media_cache_key(thread_id, str(message.attachment_id))
        item_key = self._media_item_key(cache_key, widget_key)
        max_width = available if available is not None else self._media_available_width()
        if tile:
            max_width -= 2 * TILE_PADDING
        max_width = max(1, max_width)
        pixel_size = self._media_pixel_size_for(message, cache_key, media_image)
        desired = media_cell_box(
            pixel_size,
            max_width,
            TILE_HEIGHT if tile else SINGLE_MEDIA_MAX_HEIGHT,
            tile=tile,
        )
        current = self._media_cell_sizes.get(item_key)
        if current is None:
            self._media_cell_sizes[item_key] = desired
            return desired
        if current == desired:
            return current
        return self._correct_media_box(item_key, current, desired)

    def _media_correction_blocked(self) -> bool:
        if self._selection_owns_scroll() or self._modal_depth:
            return True
        if any(
            widget._seek_bar is not None and widget._seek_bar.dragging
            for widget in self._message_widgets.values()
        ):
            return True
        if self._history_loading or self._window_extension_pending:
            return True
        player = self._inline_player
        if player is not None and not player.stopped:
            return True
        audio = self._audio_player
        return audio is not None and not audio.stopped and not audio.paused

    def _correct_media_box(
        self,
        item_key: tuple[str, str, str, int],
        current: tuple[int, int],
        desired: tuple[int, int],
    ) -> tuple[int, int]:
        """Apply a size correction only where it cannot move the reading row."""
        thread_id = self._selected_id
        widget_key = (item_key[1], item_key[2], item_key[3])
        widget = self._message_widgets.get(widget_key)
        if thread_id is None or self._rendered_thread_id != thread_id or widget is None:
            self._media_cell_sizes[item_key] = desired
            self._pending_media_boxes.pop(item_key, None)
            return desired
        view = self._mounted_conversation()
        if view is None:
            return current
        viewport_height = (
            view.scrollable_content_region.height
            or view.content_region.height
            or view.size.height
        )
        region = self._view_region(widget)
        scroll_y = view.scroll_offset.y
        if viewport_height <= 0 or region.height <= 0:
            self._pending_media_boxes[item_key] = desired
            self._schedule_media_box_settle()
            return current
        if region.y >= scroll_y + viewport_height:
            # Entirely below: no visible row can move.
            self._media_cell_sizes[item_key] = desired
            self._pending_media_boxes.pop(item_key, None)
            return desired
        if region.bottom <= scroll_y and not self._media_correction_blocked():
            # Entirely above: compensate in the same gated painted frame.
            self._mark_history_paint_pending(thread_id)
            if view.is_pinned:
                view.anchor()
            elif thread_id not in self._history_hold:
                self._capture_history_hold(thread_id)
            self._media_cell_sizes[item_key] = desired
            self._pending_media_boxes.pop(item_key, None)
            self.call_after_refresh(self._apply_history_hold, thread_id)
            return desired
        # Visible, blocked, or not yet laid out: fit inside the old box now
        # and settle only after scrolling has been idle for ~0.5 seconds.
        self._pending_media_boxes[item_key] = desired
        self._schedule_media_box_settle()
        return current

    def _schedule_media_box_settle(self) -> None:
        if self._shutting_down:
            return
        if self._media_box_timer is not None:
            self._media_box_timer.stop()
        self._media_box_timer = self.set_timer(0.5, self._settle_media_boxes)

    def _settle_media_boxes(self) -> None:
        self._media_box_timer = None
        if self._shutting_down or not self._pending_media_boxes:
            return
        thread_id = self._selected_id
        if thread_id is None or self._rendered_thread_id != thread_id:
            self._pending_media_boxes.clear()
            return
        if self._media_correction_blocked():
            self._schedule_media_box_settle()
            return
        idle_for = time.monotonic() - max(
            self._last_user_input_time,
            self._user_scroll_intent_at,
        )
        if idle_for < 0.5:
            self._media_box_timer = self.set_timer(
                0.5 - idle_for, self._settle_media_boxes
            )
            return
        view = self._mounted_conversation()
        if view is None:
            self._pending_media_boxes.clear()
            return
        if view.scroll_target_y != view.scroll_y:
            self._media_box_timer = self.set_timer(0.1, self._settle_media_boxes)
            return

        scroll_y = view.scroll_offset.y
        needs_hold = False
        for item_key in self._pending_media_boxes:
            widget = self._message_widgets.get((item_key[1], item_key[2], item_key[3]))
            if widget is None:
                continue
            region = self._view_region(widget)
            if region.height > 0 and region.y < scroll_y + (
                view.scrollable_content_region.height or view.content_region.height
            ):
                needs_hold = True
                break
        if needs_hold:
            self._mark_history_paint_pending(thread_id)
            if view.is_pinned:
                view.anchor()
            elif thread_id not in self._history_hold:
                self._capture_history_hold(thread_id)

        pending = self._pending_media_boxes
        self._pending_media_boxes = {}
        groups: set[MediaGroup] = set()
        for item_key, desired in pending.items():
            self._media_cell_sizes[item_key] = desired
            widget = self._message_widgets.get((item_key[1], item_key[2], item_key[3]))
            if widget is None:
                continue
            parent = widget.parent
            if isinstance(parent, MediaGroup):
                groups.add(parent)
            else:
                self._update_media_widget(widget)
        for group in groups:
            self._reapply_group(group)
        if needs_hold:
            if view.is_pinned:
                self.call_after_refresh(self._scroll_to_end, thread_id)
            else:
                self.call_after_refresh(self._apply_history_hold, thread_id)
        self.call_after_refresh(self._schedule_media_cull)

    @staticmethod
    def _media_item_key(
        cache_key: str, widget_key: tuple[str, str, int]
    ) -> tuple[str, str, str, int]:
        """Identify one media region, including its album occurrence."""
        return (cache_key, widget_key[0], widget_key[1], widget_key[2])

    def _prepare_image_widget(self, widget: ImageWidget) -> None:
        """Start off-thread scaling/encoding for one mounted media slot."""
        image = widget._image
        if self._shutting_down or not isinstance(image, PILImage.Image):
            return
        cell_size = widget._preparation_cell_size()
        if cell_size is None:
            return
        key = widget._preparation_key(cell_size)
        if key is None:
            return
        if widget._prepared_key == key and widget._renderable is not None:
            return
        if widget._prepare_inflight_key == key:
            return
        widget._prepare_token += 1
        token = widget._prepare_token
        widget._prepare_inflight_key = key
        worker = self.run_worker(
            self._do_prepare_image_widget(widget, image, cell_size, key, token),
            name="m-tui-image-render",
            exclusive=False,
            exit_on_error=False,
        )
        widget._prepare_worker = worker
        self._image_prepare_workers[(id(widget), token)] = worker

    async def _do_prepare_image_widget(
        self,
        widget: ImageWidget,
        image: PILImage.Image,
        cell_size: tuple[int, int],
        key: tuple,
        token: int,
    ) -> None:
        worker_key = (id(widget), token)

        def current() -> bool:
            return bool(
                widget._prepare_token == token
                and widget._image is image
                and widget.is_attached
                and not self._shutting_down
            )

        try:
            async with self._decode_slots:
                image_id = (
                    allocate_tgp_image_id()
                    if is_tgp_renderable(widget._Renderable)
                    else None
                )
                prepared = await run_off_ui(
                    prepare_image_renderable,
                    image,
                    cell_size,
                    widget._Renderable,
                    image_id=image_id,
                )
            if not current():
                return
            if prepared.is_tgp:
                self._transmit_prepared_tgp(
                    widget, prepared, key, token, current
                )
            else:
                renderable = PreparedSegmentRenderable(
                    prepared.segments or (), prepared.cell_size
                )
                self._finish_image_preparation(
                    widget, key, token, renderable
                )
        except Exception:
            if current():
                widget._prepare_inflight_key = None
                widget.set_placeholder_text(widget._error_text)
        finally:
            self._image_prepare_workers.pop(worker_key, None)
            if widget._prepare_token == token:
                widget._prepare_worker = None
                widget._prepare_inflight_key = None

    def _finish_image_preparation(
        self,
        widget: ImageWidget,
        key: tuple,
        token: int,
        renderable: object,
    ) -> None:
        if widget._prepare_token != token or not widget.is_attached:
            return
        _cleanup_image_widget(widget)
        widget._renderable = renderable
        widget._prepared_key = key
        widget._prepare_inflight_key = None
        try:
            _install_safe_tgp_cleanup(renderable, self)
        except Exception:
            pass
        widget.set_placeholder_text("")
        widget.refresh(layout=False)

    def _write_terminal(self, sequence: str) -> None:
        driver = getattr(self, "_driver", None)
        if driver is not None:
            driver.write(sequence)
            return
        import sys

        if sys.__stdout__ is not None:
            sys.__stdout__.write(sequence)

    def _flush_terminal(self) -> None:
        driver = getattr(self, "_driver", None)
        if driver is not None:
            driver.flush()
        else:
            import sys

            if sys.__stdout__ is not None:
                sys.__stdout__.flush()

    def _transmit_prepared_tgp(
        self,
        widget: ImageWidget,
        prepared: PreparedImage,
        key: tuple,
        token: int,
        current: Callable[[], bool],
    ) -> None:
        """Write one complete prepared upload without yielding to other writers."""
        image_id = prepared.image_id
        sequence = prepared.tgp_sequence
        if image_id is None or sequence is None:
            raise ValueError("incomplete prepared TGP upload")
        if not current():
            return
        try:
            # Keep this as one synchronous driver write: Kitty has only one
            # in-progress upload, so chunks from different images must never
            # be interleaved with this sequence or with deletes/video frames.
            self._write_terminal(sequence)
            self._flush_terminal()
        except BaseException:
            self._write_terminal(_safe_tgp_delete(image_id))
            self._flush_terminal()
            raise
        if not current():
            self._write_terminal(_safe_tgp_delete(image_id))
            self._flush_terminal()
            return
        renderable = PreparedTGPRenderable(
            image_id, prepared.pixel_size, prepared.cell_size
        )
        self._finish_image_preparation(widget, key, token, renderable)

    def _media_widget_wanted(
        self, widget_key: tuple[str, str, int], cache_key: str
    ) -> bool:
        if widget_key in self._media_active_widgets:
            return True
        if widget_key in self._media_manual_widgets:
            return True
        if widget_key == self._media_viewer_widget:
            return True
        player = self._inline_player
        if (
            player is not None
            and not player.stopped
            and player.thread_id == self._selected_id
            and player.cache_key == cache_key
            and player.message_widget.widget_key == widget_key
        ):
            return True
        audio = self._audio_player
        return bool(
            audio is not None
            and not audio.stopped
            and audio.thread_id == self._selected_id
            and audio.cache_key == cache_key
            and audio.widget_key == widget_key
        )

    def _media_row_wanted(self, cache_key: str) -> bool:
        """True when a media row, not a reply thumbnail, wants this key.

        Only rows are decoded at row size; a key wanted just by a thumbnail
        may still be downloaded, revalidated and get its poster file.
        """
        if cache_key in self._media_active or cache_key in self._media_manual_wanted:
            return True
        if cache_key == self._media_viewer_key:
            return True
        player = self._inline_player
        if (
            player is not None
            and not player.stopped
            and player.thread_id == self._selected_id
            and player.cache_key == cache_key
        ):
            return True
        audio = self._audio_player
        return bool(
            audio is not None
            and not audio.stopped
            and audio.thread_id == self._selected_id
            and audio.cache_key == cache_key
        )

    def _media_key_wanted(self, cache_key: str) -> bool:
        """True when this key may start work in the current layout pass."""
        return (
            self._media_row_wanted(cache_key)
            or cache_key in self._reply_thumb_active
        )

    def _media_protected_keys(self) -> set[str]:
        keys = self._media_wanted | self._media_manual_wanted
        if self._media_viewer_key is not None:
            keys.add(self._media_viewer_key)
        player = self._inline_player
        if (
            player is not None
            and not player.stopped
            and player.thread_id == self._selected_id
        ):
            keys.add(player.cache_key)
        audio = self._audio_player
        if (
            audio is not None
            and not audio.stopped
            and audio.thread_id == self._selected_id
        ):
            keys.add(audio.cache_key)
        return keys

    def _schedule_media_cull(self) -> None:
        """Trailing 100 ms debounce with a 300 ms max wait.

        The trailing edge means the final scroll position always wins, but
        during a long continuous scroll the trailing timer never fires.
        The max-wait timer guarantees work starts at most 300 ms after the
        first unserved request, so photos load while scrolling.
        """
        if not self._ui_ready or self._shutting_down:
            return
        if self._media_cull_timer is not None:
            self._media_cull_timer.stop()
        else:
            # First call in a burst: arm the max-wait timer.
            if self._media_cull_max_timer is not None:
                self._media_cull_max_timer.stop()
            self._media_cull_max_timer = self.set_timer(
                0.3, self._media_cull_max_fired
            )
        self._media_cull_timer = self.set_timer(0.1, self._media_cull_timer_fired)

    def _media_cull_timer_fired(self) -> None:
        self._media_cull_timer = None
        if self._media_cull_max_timer is not None:
            self._media_cull_max_timer.stop()
            self._media_cull_max_timer = None
        if self._shutting_down or self._mounted_conversation() is None:
            return
        self._recompute_media_wanted()

    def _media_cull_max_fired(self) -> None:
        """Max-wait fired: run the pass even if the trailing timer is pending."""
        self._media_cull_max_timer = None
        if self._media_cull_timer is not None:
            self._media_cull_timer.stop()
            self._media_cull_timer = None
        if self._shutting_down or self._mounted_conversation() is None:
            return
        self._recompute_media_wanted()

    def _reset_media_culling(self, previous_thread: str | None) -> None:
        if self._media_cull_timer is not None:
            self._media_cull_timer.stop()
            self._media_cull_timer = None
        if self._media_cull_max_timer is not None:
            self._media_cull_max_timer.stop()
            self._media_cull_max_timer = None
        self._media_wanted.clear()
        self._media_wanted_widgets.clear()
        self._media_active.clear()
        self._media_active_widgets.clear()
        self._media_manual_wanted.clear()
        self._media_manual_widgets.clear()
        self._media_viewer_key = None
        self._media_viewer_widget = None
        self._media_viewer_message_id = None
        self._media_viewer_resume_inline = None
        self._media_viewer_scroll = None
        self._media_viewer_focus = None
        self._reply_thumbs.clear()
        self._reply_thumb_boxes.clear()
        self._reply_thumb_active.clear()
        self._reply_thumb_failed.clear()
        self._reply_thumb_loading.clear()
        if previous_thread is None:
            return
        for cache_key, thread_id in list(self._media_decode_threads.items()):
            if thread_id != previous_thread:
                continue
            self._media_load_tokens.pop(cache_key, None)
            self._media_image_loading.discard(cache_key)
            self._media_decode_threads.pop(cache_key, None)
            worker = self._media_decode_workers.pop(cache_key, None)
            if worker is not None:
                worker.cancel()

    def _remember_media_cell_sizes(self) -> None:
        """Track geometry without replacing reserved boxes with render output."""
        thread_id = self._selected_id
        if thread_id is None or self._rendered_thread_id != thread_id:
            return
        view = self._mounted_conversation()
        if view is None:
            return
        width = view.content_region.width or view.size.width
        if width > 0:
            self._media_cell_width = width
        for widget_key, widget in self._message_widgets.items():
            if not widget.message.attachment_id or widget._media_cell_size is None:
                continue
            cache_key = media_cache_key(thread_id, str(widget.message.attachment_id))
            item_key = self._media_item_key(cache_key, widget_key)
            self._media_cell_sizes.setdefault(item_key, widget._media_cell_size)
            self._media_displayed.add(item_key)

    def _media_display_for_widget(
        self,
        message: Message,
        widget_key: tuple[str, str, int],
        *,
        tile: bool = False,
        available: int | None = None,
    ) -> tuple[str | None, object | None, str, tuple[int, int] | None]:
        media_text, media_image, media_kind = self._media_display_for(
            message, widget_key=widget_key
        )
        cell_size = None
        if (
            media_kind in {"image", "video"}
            and message.attachment_id
            and not message.unsent
        ):
            cell_size = self._media_box_for_widget(
                message,
                widget_key,
                media_image,
                tile=tile,
                available=available,
            )
        return media_text, media_image, media_kind, cell_size

    def _update_media_widget(self, widget: MessageWidget) -> None:
        thread_id = self._selected_id
        if (
            thread_id is None
            or self._rendered_thread_id != thread_id
            or self._mounted_conversation() is None
        ):
            return
        parent = widget.parent
        if isinstance(parent, MediaGroup):
            # Tiles are laid out by their group; re-apply the whole group so
            # box sizes stay consistent across its tiles.
            self._reapply_group(parent)
            return
        media_text, media_image, media_kind, cell_size = (
            self._media_display_for_widget(widget.message, widget.widget_key)
        )
        if media_image is None:
            _cleanup_image_widget(widget._image_widget)
        # Quotes and thumbnails only change in _render_messages; this runs for
        # dozens of rows on every scroll pass.
        widget.update(
            widget.message,
            selected=widget._selected,
            album_index=widget._album_index,
            album_size=widget._album_size,
            media_text=media_text,
            media_image=media_image,
            media_kind=media_kind,
            media_cell_size=cell_size,
        )

    def _refresh_media_item(self, thread_id: str, cache_key: str) -> None:
        """Repaint only rows for one attachment, never the whole message list."""
        if (
            self._shutting_down
            or self._selected_id != thread_id
            or self._rendered_thread_id != thread_id
            or self._mounted_conversation() is None
        ):
            return
        seen_groups: set[int] = set()
        for widget in list(self._message_widgets.values()):
            attachment_id = str(widget.message.attachment_id)
            if attachment_id and media_cache_key(thread_id, attachment_id) == cache_key:
                parent = widget.parent
                if isinstance(parent, MediaGroup):
                    if id(parent) in seen_groups:
                        continue
                    seen_groups.add(id(parent))
                self._update_media_widget(widget)
        self._refresh_reply_thumbs(cache_key)
        self._schedule_media_cull()

    def _recompute_media_wanted(self) -> None:
        thread_id = self._selected_id
        if (
            not self._ui_ready
            or self._shutting_down
            or thread_id is None
            or self._rendered_thread_id != thread_id
        ):
            return
        view = self._mounted_conversation()
        if view is None:
            return
        viewport_height = (
            view.scrollable_content_region.height
            or view.content_region.height
            or view.size.height
        )
        if viewport_height <= 0:
            return
        widgets = list(self._message_widgets.values())
        if widgets and view.virtual_size.height <= 0:
            # A freshly opened chat has no trustworthy geometry yet. Layout
            # notifications will schedule another pass; do not enqueue all.
            return
        self._remember_media_cell_sizes()
        scroll_y = view.scroll_offset.y
        viewport_bottom = scroll_y + viewport_height

        # Inline playback survives partial overlap and popup modals, but a
        # completely off-screen player is stopped and restored to its poster.
        player = self._inline_player
        if player is not None and not player.stopped and not self._modal_depth:
            region = player.widget.region
            viewport = view.scrollable_content_region
            partly_visible = (
                region.width <= 0
                or region.height <= 0
                or (
                    region.right > viewport.x
                    and region.x < viewport.right
                    and region.bottom > viewport.y
                    and region.y < viewport.bottom
                )
            )
            if not partly_visible:
                self._stop_inline(restore=True, release_manual=True)

        # A completely off-screen audio player is stopped and reaped too.
        # Content coordinates are used: compositor regions are unreliable
        # for widgets far outside the viewport.
        audio = self._audio_player
        if audio is not None and not audio.stopped and not self._modal_depth:
            audio_widget = self._message_widgets.get(audio.widget_key)
            if audio_widget is not None:
                region = self._view_region(audio_widget)
                partly_visible = (
                    region.bottom > scroll_y and region.y < viewport_bottom
                )
                if not partly_visible:
                    self._stop_audio()

        extended_top = scroll_y - 1.5 * viewport_height
        extended_bottom = scroll_y + 2.5 * viewport_height
        wanted_entries: list[
            tuple[int, float, float, int, Message, str, tuple[str, str, int]]
        ] = []
        for index, (message, widget_key, _album_index, _album_size) in enumerate(
            self._compute_widget_keys(self._current_messages)
        ):
            if not message.attachment_id or message.unsent:
                continue
            if (message.attachment_kind or "file") not in {"image", "video", "audio"}:
                continue
            widget = self._message_widgets.get(widget_key)
            if widget is None:
                continue
            region = self._view_region(widget)
            if region.height <= 0:
                continue
            if region.y >= extended_bottom or region.bottom <= extended_top:
                continue
            if region.y < viewport_bottom and region.bottom > scroll_y:
                distance = 0.0
            elif region.bottom <= scroll_y:
                distance = float(scroll_y - region.bottom)
            else:
                distance = float(region.y - viewport_bottom)
            center_distance = abs(
                region.y + region.height / 2 - (scroll_y + viewport_height / 2)
            )
            cache_key = media_cache_key(thread_id, str(message.attachment_id))
            wanted_entries.append(
                (
                    0 if distance == 0 else 1,
                    distance,
                    center_distance,
                    index,
                    message,
                    cache_key,
                    widget_key,
                )
            )
        wanted_entries.sort(key=lambda item: item[:4])
        active_entries = wanted_entries[:_MEDIA_WORK_WINDOW]
        old_active_widgets = set(self._media_active_widgets)
        self._media_wanted = {item[5] for item in wanted_entries}
        self._media_wanted_widgets = {item[6] for item in wanted_entries}
        self._media_active = {item[5] for item in active_entries}
        self._media_active_widgets = {item[6] for item in active_entries}
        self._media_wanted_clock += 1
        for cache_key in self._media_protected_keys():
            self._media_last_wanted[cache_key] = self._media_wanted_clock

        # A narrowed window drops a quoted pair to one picture and a widened
        # one brings the second back, so only a width change rewrites specs.
        width = self._media_available_width()
        if width != self._reply_thumb_width:
            self._reply_thumb_width = width
            for widget in self._message_widgets.values():
                if not widget._tile_mode:
                    widget.set_reply_thumb(self._reply_thumb_for(widget.message))
            for group in self._media_groups:
                tile = group.tiles.get(group.tile_keys[0]) if group.tile_keys else None
                if tile is not None:
                    group.set_reply_thumb(self._reply_thumb_for(tile.message))

        # Reply thumbnails want work the way rows do: same extended window,
        # same visible-first order, and the same work budget counted apart.
        hosts = self._reply_thumb_hosts()
        thumb_entries: list[tuple[int, float, float, int, ReplyThumbHost]] = []
        for order, host in enumerate(hosts):
            spec = host._reply_thumb
            strip = host._reply_thumb_strip
            if spec is None or strip is None or strip.parent is None:
                continue
            region = self._view_region(strip)
            if region.height <= 0:
                continue
            if region.y >= extended_bottom or region.bottom <= extended_top:
                continue
            if region.y < viewport_bottom and region.bottom > scroll_y:
                distance = 0.0
            elif region.bottom <= scroll_y:
                distance = float(scroll_y - region.bottom)
            else:
                distance = float(region.y - viewport_bottom)
            center_distance = abs(
                region.y + region.height / 2 - (scroll_y + viewport_height / 2)
            )
            thumb_entries.append(
                (0 if distance == 0 else 1, distance, center_distance, order, host)
            )
        thumb_entries.sort(key=lambda item: item[:4])
        active_thumbs = thumb_entries[:_MEDIA_WORK_WINDOW]
        # A strip counts as one host: every key of a visible host is active.
        for host in hosts:
            host._reply_thumb_visible = False
        thumb_keys: list[str] = []
        for item in active_thumbs:
            host = item[4]
            host._reply_thumb_visible = True
            spec = host._reply_thumb
            if spec is None:
                continue
            for thumb in spec.items:
                if thumb.cache_key not in thumb_keys:
                    thumb_keys.append(thumb.cache_key)
        self._reply_thumb_active = set(thumb_keys)

        # Queued but not-started work leaves with the wanted set. Remaining
        # entries are reprioritized visible-first, then by distance.
        self._media_queue[:] = [
            entry for entry in self._media_queue
            if entry[0] == thread_id and self._media_key_wanted(entry[2])
        ]
        priority: dict[str, int] = {}
        for index, item in enumerate(active_entries):
            priority.setdefault(item[5], index)
        for item in active_thumbs:
            spec = item[4]._reply_thumb
            if spec is None:
                continue
            for thumb in spec.items:
                priority.setdefault(thumb.cache_key, len(priority))
        self._media_queue.sort(key=lambda entry: priority.get(entry[2], len(priority)))

        affected_widgets = (
            old_active_widgets
            | self._media_active_widgets
            | self._media_manual_widgets
        )
        if self._media_viewer_widget is not None:
            affected_widgets.add(self._media_viewer_widget)
        view_height = view.content_region.height or viewport_height
        # Exact bottom test: after the user scrolls up even one notch, the
        # view must not be re-pinned.  A 2-row tolerance would match one
        # wheel notch and snap the view back to the end.
        was_at_bottom = not self._selection_owns_scroll() and (
            view.is_pinned
            or scroll_y >= view.max_scroll_y
        )
        if not was_at_bottom:
            for widget_key in affected_widgets:
                widget = self._message_widgets.get(widget_key)
                if widget is not None and widget.virtual_region.bottom <= scroll_y:
                    self._capture_history_hold(thread_id)
                    break

        # Start work in priority order before updating any rows. Mounting is
        # still decided per widget region, independently for album items.
        for (
            _visible,
            _distance,
            _center,
            _index,
            message,
            _cache_key,
            widget_key,
        ) in active_entries:
            self._media_display_for(message, widget_key=widget_key)
        self._media_queue.sort(key=lambda entry: priority.get(entry[2], len(priority)))
        for widget_key, widget in list(self._message_widgets.items()):
            if widget_key in affected_widgets:
                self._update_media_widget(widget)
        for cache_key in thumb_keys:
            self._drive_reply_thumb(cache_key)
        for host in hosts:
            self._push_reply_images(host, visible=host._reply_thumb_visible)
        self._evict_decoded_images()
        if was_at_bottom:
            self.call_after_refresh(self._scroll_to_end, thread_id)
        elif thread_id in self._history_hold:
            self.call_after_refresh(self._apply_history_hold, thread_id)
        self.call_after_refresh(self._remember_media_cell_sizes)

    # -- reply thumbnails --------------------------------------------------

    def _index_reply_targets(self, messages: list[Message]) -> None:
        """Index every message by id: its album parts, in display order."""
        targets: dict[str, list[Message]] = {}
        # Refilled by _reply_thumb_for for every host of this same render.
        self._reply_thumb_targets.clear()
        for message in messages:
            if not message.id:
                continue
            targets.setdefault(str(message.id), []).append(message)
        self._reply_targets = targets

    def _reply_thumb_for(self, message: Message) -> ReplyThumbSpec | None:
        """Thumbnail spec for one reply row, None when it quotes no media."""
        reply_to = message.reply_to
        if reply_to is None or not reply_to.id or message.unsent:
            return None
        targets = self._reply_targets.get(str(reply_to.id))
        if (
            not targets
            or is_messenger_label(str(targets[0].text))
            # A view-once photo is never thumbnailed, opened or not.
            or targets[0].view_once
        ):
            return None
        # Album index is the position in the album, not among the pictures.
        candidates = [
            (index, item)
            for index, item in enumerate(targets)
            if item.attachment_id
            and not item.unsent
            and (item.attachment_kind or "file") in {"image", "video"}
        ]
        if not candidates:
            return None
        # Every attachment of the quote counts, shown as a picture or not.
        all_attachments = sum(1 for item in targets if item.attachment_id)
        first_index, first = candidates[0]
        if len(candidates) == 1:
            return ReplyThumbSpec(
                items=(
                    self._reply_thumb_item(first, first_index, REPLY_THUMB_MAX_WIDTH),
                ),
                remaining=all_attachments - 1,
            )
        second_index, second = candidates[1]
        pair = ReplyThumbSpec(
            items=(
                self._reply_thumb_item(first, first_index, REPLY_THUMB_PAIR_WIDTH),
                self._reply_thumb_item(second, second_index, REPLY_THUMB_PAIR_WIDTH),
            ),
            remaining=all_attachments - 2,
        )
        if pair.width > self._media_available_width():
            # Narrow window: one picture, the rest counted as hidden.
            return ReplyThumbSpec(items=(pair.items[0],), remaining=all_attachments - 1)
        return pair

    def _reply_thumb_item(
        self, target: Message, album_index: int, max_width: int
    ) -> ReplyThumbItem:
        """One reserved thumbnail for one attachment of the quoted message."""
        cache_key = self._cache_key_for(target)
        self._reply_thumb_targets[cache_key] = target
        box = self._reply_thumb_boxes.get((cache_key, max_width))
        if box is None:
            box = (max_width, REPLY_THUMB_MAX_HEIGHT)
            pixel_size = self._media_pixel_size_for(target, cache_key, None)
            if pixel_size != UNKNOWN_MEDIA_PIXEL_SIZE:
                box = media_cell_box(pixel_size, max_width, REPLY_THUMB_MAX_HEIGHT)
            # Learned once: an arriving picture never changes a reserved row.
            self._reply_thumb_boxes[(cache_key, max_width)] = box
        label = "Photo" if (target.attachment_kind or "") == "image" else "Video"
        return ReplyThumbItem(
            cache_key=cache_key, label=label, box=box, album_index=album_index
        )

    def _reply_thumb_px(self) -> tuple[int, int]:
        """Pixel box a thumbnail decodes at: the cells it may show in."""
        from textual_image._terminal import get_cell_size

        cell = get_cell_size()
        return (
            max(
                1,
                round(
                    REPLY_THUMB_MAX_WIDTH
                    * max(1, cell.width)
                    * INLINE_IMAGE_HEADROOM
                ),
            ),
            max(
                1,
                round(
                    REPLY_THUMB_MAX_HEIGHT
                    * max(1, cell.height)
                    * INLINE_IMAGE_HEADROOM
                ),
            ),
        )

    def _reply_thumb_hosts(self) -> list[ReplyThumbHost]:
        """Mounted rows and groups that carry a reply thumbnail."""
        hosts: list[ReplyThumbHost] = [
            widget
            for widget in self._message_widgets.values()
            if not widget._tile_mode and widget._reply_thumb is not None
        ]
        hosts.extend(
            group for group in self._media_groups if group._reply_thumb is not None
        )
        return hosts

    def _reply_thumb_images(self, spec: ReplyThumbSpec) -> dict[str, object]:
        """The small decodes this spec can show now, by cache key."""
        images: dict[str, object] = {}
        for item in spec.items:
            stored = self._reply_thumbs.get(item.cache_key)
            if stored is not None:
                images[item.cache_key] = stored[1]
        return images

    def _push_reply_images(
        self, host: ReplyThumbHost, *, visible: bool = True
    ) -> None:
        """Give one host the pictures it shows now, or free them."""
        spec = host._reply_thumb
        strip = host._reply_thumb_strip
        if spec is None or strip is None:
            return
        strip.set_images(self._reply_thumb_images(spec) if visible else {})

    def _sync_reply_row(self, widget: MessageWidget, message: Message) -> None:
        """Refresh one row's quote and thumbnails for ``message``.

        Called before ``update(message)``, so the widget's own message is
        still the old one and must not be read here.
        """
        reply_to = message.reply_to
        if reply_to is not None:
            widget.set_reply_quote(self._reply_quote_text(reply_to))
        widget.set_reply_thumb(self._reply_thumb_for(message))
        self._push_reply_images(widget, visible=widget._reply_thumb_visible)

    def _drive_reply_thumb(self, cache_key: str) -> None:
        """Advance one visible thumbnail: disk cache, download or decode."""
        target = self._reply_thumb_targets.get(cache_key)
        if target is None:
            return
        needed = self._reply_thumb_px()
        stored = self._reply_thumbs.get(cache_key)
        if stored is not None and (
            stored[0][0] >= needed[0] and stored[0][1] >= needed[1]
        ):
            # Keep the LRU order: a shown thumbnail is the most recent one.
            self._reply_thumbs[cache_key] = self._reply_thumbs.pop(cache_key)
            return
        if (
            cache_key in self._reply_thumb_failed
            or cache_key in self._media_failed
            or cache_key in self._media_retry_pending
        ):
            return
        if cache_key not in self._media_ready:
            self._try_load_from_disk_cache(
                target, cache_key, target.attachment_kind or "file"
            )
            if (
                cache_key not in self._media_ready
                and cache_key not in self._media_loading
                and self._eligible_for_auto_download(target)
            ):
                self._enqueue_media_download(target)
            return
        if (
            cache_key not in self._media_detected
            or cache_key in self._media_image_loading
            or cache_key in self._reply_thumb_loading
        ):
            return
        path = self._media_ready.get(cache_key)
        thread_id = self._selected_id
        if path is None or thread_id is None:
            return
        self._media_load_token_counter += 1
        token = self._media_load_token_counter
        self._reply_thumb_loading[cache_key] = token
        self.run_worker(
            self._do_load_reply_thumb(
                cache_key,
                path,
                thread_id,
                str(target.attachment_id),
                needed,
                token,
            ),
            name="m-tui-reply-thumb",
            exclusive=False,
            exit_on_error=False,
        )

    async def _do_load_reply_thumb(
        self,
        cache_key: str,
        path: Path,
        thread_id: str,
        attachment_id: str,
        box_px: tuple[int, int],
        token: int,
    ) -> None:
        """Decode one small still off the UI thread; no pixel work elsewhere."""
        def current() -> bool:
            return bool(
                self._reply_thumb_loading.get(cache_key) == token
                and thread_id == self._selected_id
                and not self._shutting_down
                and cache_key in self._reply_thumb_targets
            )

        try:
            source = path
            if self._media_detected.get(cache_key) in {"gif", "video"}:
                poster = self._media_poster.get(cache_key)
                if poster is None or not poster.exists():
                    poster = poster_cache_path(thread_id, attachment_id)
                    if not poster.exists():
                        await run_off_ui(extract_poster_frame, path, poster)
                    self._media_poster[cache_key] = poster
                source = poster
            async with self._decode_slots:
                decoded = self._media_images.get(cache_key)
                if decoded is None:
                    decoded = self._media_poster_images.get(cache_key)
                if isinstance(decoded, PILImage.Image):
                    image = await run_off_ui(_shrink_image, decoded, box_px)
                else:
                    image = await run_off_ui(
                        load_display_image, source, box_px[0], box_px[1]
                    )
            if not current():
                return
            self._reply_thumbs[cache_key] = (box_px, image)
            self._reply_thumb_failed.discard(cache_key)
        except Exception:
            # A late failure from a closed chat must not mark it failed.
            if current():
                self._reply_thumb_failed.add(cache_key)
        finally:
            if self._reply_thumb_loading.get(cache_key) == token:
                self._reply_thumb_loading.pop(cache_key, None)
            # Push a finished picture into the visible slots at once.  This
            # cannot loop: a stored decode satisfies the size check, a failure
            # leaves the key in _reply_thumb_failed, and a discarded result
            # still has its newer token in _reply_thumb_loading.
            self._refresh_reply_thumbs(cache_key)

    def _refresh_reply_thumbs(self, cache_key: str) -> None:
        """Repaint only the thumbnails of one attachment."""
        if self._shutting_down:
            return
        if cache_key in self._reply_thumb_active:
            self._drive_reply_thumb(cache_key)
        for host in self._reply_thumb_hosts():
            spec = host._reply_thumb
            if spec is None:
                continue
            if not any(item.cache_key == cache_key for item in spec.items):
                continue
            # Off-screen hosts drop their pictures so terminal memory is freed.
            self._push_reply_images(host, visible=host._reply_thumb_visible)

    def _evict_reply_thumbs(self) -> None:
        """Drop the oldest thumbnails which are not on screen."""
        for cache_key in list(self._reply_thumbs):
            if len(self._reply_thumbs) <= self._MAX_REPLY_THUMBS:
                break
            if cache_key in self._reply_thumb_active:
                continue
            self._reply_thumbs.pop(cache_key, None)

    def _media_display_for(
        self,
        message: Message,
        *,
        widget_key: tuple[str, str, int] | None = None,
    ) -> tuple[str | None, object | None, str]:
        """Return (hint_text, PIL_image_or_None, kind) for a message.

        All loading side effects are gated by the current wanted set. Disk
        cache hits never require an RPC, and image decode happens off-thread.
        """
        if not message.attachment_id or message.unsent:
            return None, None, ""
        kind = message.attachment_kind or "file"
        cache_key = self._cache_key_for(message)
        player = self._inline_player
        if (
            player is not None
            and not player.stopped
            and player.matches(str(self._selected_id or ""), str(message.id), cache_key)
            and (
                widget_key is None
                or player.message_widget.widget_key == widget_key
            )
        ):
            return (
                player.hint_text,
                self._media_poster_images.get(cache_key),
                "video",
            )

        if kind == "audio":
            return self._audio_display_for(message, cache_key, widget_key)
        if kind in {"file", ""} or kind not in {"image", "video"}:
            name = caption_attachment_name(str(message.text))
            return (
                file_row_text(
                    name,
                    size_bytes=message.attachment_size,
                    width=self._media_row_width(),
                ),
                None,
                "file",
            )
        if cache_key in self._media_retry_pending:
            label = "photo" if kind == "image" else "video"
            return f"Loading {label}...", None, kind
        if cache_key in self._media_failed:
            label = "Photo" if kind == "image" else "Video"
            reason = self._media_errors.get(cache_key, "")
            detail = f": {reason}" if reason else ""
            return f"{label} failed to load{detail}. Press o to retry.", None, kind

        wanted = self._media_key_wanted(cache_key)
        show_image = (
            wanted
            if widget_key is None
            else self._media_widget_wanted(widget_key, cache_key)
        )
        if cache_key not in self._media_ready and wanted:
            self._try_load_from_disk_cache(message, cache_key, kind)
        if cache_key in self._media_revalidating:
            label = "photo" if kind == "image" else "video"
            return f"Loading {label}...", None, kind
        if cache_key in self._media_ready:
            detected = self._media_detected.get(cache_key, kind)
            is_video = detected in {"gif", "video"} or kind == "video"
            if is_video:
                duration = self._media_duration.get(cache_key)
                label = "GIF" if detected == "gif" else "video"
                if duration is not None and duration > 0:
                    hint = f"\u25b6 {label} {format_duration(duration)}, press o to play"
                else:
                    hint = f"\u25b6 {label}, press o to play"
                poster_img = self._media_poster_images.get(cache_key) if show_image else None
                if poster_img is not None and self._media_stored_too_small(cache_key):
                    # The shown size grew past this decode; decode again.
                    self._media_poster_images.pop(cache_key, None)
                    self._media_decoded_bytes.pop(cache_key, None)
                    self._media_decode_box.pop(cache_key, None)
                    poster_img = None
                if (
                    wanted
                    and self._media_poster_images.get(cache_key) is None
                    and cache_key not in self._media_poster_failed
                    and cache_key not in self._media_image_loading
                ):
                    self._load_media_image_off_thread(
                        cache_key,
                        thread_id=str(self._selected_id or ""),
                        attachment_id=str(message.attachment_id),
                    )
                return hint, poster_img, "video"
            img = self._media_images.get(cache_key) if show_image else None
            if img is not None and self._media_stored_too_small(cache_key):
                # The shown size grew past this decode; decode again larger.
                self._media_images.pop(cache_key, None)
                self._media_decoded_bytes.pop(cache_key, None)
                self._media_decode_box.pop(cache_key, None)
                img = None
            if img is not None:
                return None, img, "image"
            if (
                wanted
                and self._media_images.get(cache_key) is None
                and cache_key not in self._media_image_loading
            ):
                self._load_media_image_off_thread(
                    cache_key,
                    thread_id=str(self._selected_id or ""),
                    attachment_id=str(message.attachment_id),
                )
            return "Loading photo...", None, "image"
        if cache_key in self._media_loading:
            label = "photo" if kind == "image" else "video"
            return f"Loading {label}...", None, kind
        if self._eligible_for_auto_download(message):
            if wanted:
                self._enqueue_media_download(message)
            label = "photo" if kind == "image" else "video"
            return f"Loading {label}...", None, kind
        label = "Photo" if kind == "image" else "Video"
        return f"{label} not downloaded. Press o to fetch.", None, kind

    def _media_row_width(self) -> int:
        """Column budget for one-line attachment rows (audio/file)."""
        try:
            view = self.query_one("#conversation", ConversationView)
            width = view.content_region.width or view.size.width
        except Exception:
            width = self._width
        return max(16, width - 4)

    def _sync_message_seek_bar(self, widget: MessageWidget) -> None:
        """Keep exactly one active player's SeekBar in its existing hint row."""
        thread_id = str(self._selected_id or "")
        cache_key = media_cache_key(thread_id, str(widget.message.attachment_id))
        audio = self._audio_player
        if (
            audio is not None
            and not audio.stopped
            and audio.widget_key == widget.widget_key
            and audio.matches(thread_id, str(widget.message.id), cache_key)
        ):
            widget.show_seek_bar(
                audio.position(),
                audio.duration,
                playing=not audio.paused,
                label=audio.label,
            )
            return
        player = self._inline_player
        if (
            player is not None
            and not player.stopped
            and not player.loop
            and player.message_widget is widget
            and player.matches(thread_id, str(widget.message.id), cache_key)
        ):
            widget.show_seek_bar(
                player.position(),
                player.duration,
                playing=not player.paused,
            )
            return
        widget.hide_seek_bar()

    def _refresh_inline_seek_bar(self, player: InlineVideoController) -> None:
        if self._inline_player is not player or player.stopped or player.loop:
            return
        player.message_widget.show_seek_bar(
            player.position(),
            player.duration,
            playing=not player.paused,
        )

    def _handle_seek_requested(
        self,
        widget_key: tuple[str, str, int],
        position: float,
        final: bool,
    ) -> None:
        audio = self._audio_player
        if (
            audio is not None
            and not audio.stopped
            and audio.widget_key == widget_key
        ):
            audio.seek_to(position)
            self._refresh_audio_row()
            return
        player = self._inline_player
        if (
            player is not None
            and not player.stopped
            and player.seekable
            and player.message_widget.widget_key == widget_key
        ):
            player.seek_to(position)
            self._refresh_inline_seek_bar(player)

    def _handle_seek_pause(self, widget_key: tuple[str, str, int]) -> None:
        audio = self._audio_player
        if (
            audio is not None
            and not audio.stopped
            and audio.widget_key == widget_key
        ):
            audio.toggle_pause()
            self._sync_audio_timer()
            self._refresh_audio_row()
            self._update_shortcuts()
            return
        player = self._inline_player
        if (
            player is not None
            and not player.stopped
            and player.message_widget.widget_key == widget_key
        ):
            player.toggle_pause()
            self._refresh_inline_seek_bar(player)
            self._update_shortcuts()

    def _audio_display_for(
        self,
        message: Message,
        cache_key: str,
        widget_key: tuple[str, str, int] | None,
    ) -> tuple[str | None, object | None, str]:
        """Row text for an audio attachment: player row or load state."""
        thread_id = str(self._selected_id or "")
        player = self._audio_player
        if (
            player is not None
            and not player.stopped
            and player.matches(thread_id, str(message.id), cache_key)
            and (widget_key is None or player.widget_key == widget_key)
        ):
            state = "paused" if player.paused else "playing"
            return (
                audio_row_text(
                    player.label,
                    duration=player.duration,
                    position=player.position(),
                    state=state,
                    width=self._media_row_width(),
                ),
                None,
                "audio",
            )
        if cache_key in self._media_retry_pending or cache_key in self._media_loading:
            return "Loading audio...", None, "audio"
        if cache_key in self._media_failed:
            reason = self._media_errors.get(cache_key, "")
            detail = f": {reason}" if reason else ""
            return f"Audio failed to load{detail}. Press o to retry.", None, "audio"
        wanted = (
            self._media_key_wanted(cache_key)
            if widget_key is None
            else self._media_widget_wanted(widget_key, cache_key)
        )
        if cache_key not in self._media_ready and wanted:
            self._try_load_from_disk_cache(message, cache_key, "audio")
        if cache_key in self._media_revalidating:
            return "Loading audio...", None, "audio"
        if cache_key not in self._media_ready:
            if self._eligible_for_auto_download(message):
                if wanted:
                    self._enqueue_media_download(message)
                return "Loading audio...", None, "audio"
            return "Audio not downloaded. Press o to fetch.", None, "audio"
        duration = self._media_duration.get(cache_key, 0.0)
        label = audio_label(caption_attachment_name(str(message.text)))
        return (
            audio_row_text(
                label,
                duration=duration,
                position=0.0,
                state="idle",
                width=self._media_row_width(),
            ),
            None,
            "audio",
        )

    def _try_load_from_disk_cache(self, message: Message, cache_key: str, kind: str) -> None:
        """Reuse an existing cache file without any RPC, only when wanted."""
        thread_id = self._selected_id
        if thread_id is None or not self._media_key_wanted(cache_key):
            return
        path = media_cache_path(thread_id, str(message.attachment_id))
        if not path.exists():
            return
        try:
            path.touch()
        except OSError:
            pass
        self._media_ready[cache_key] = path
        self._media_revalidating.add(cache_key)
        self.run_worker(
            self._revalidate_cached_media(thread_id, str(message.attachment_id), cache_key, path),
            name="m-tui-media-revalidate",
            exclusive=False,
            exit_on_error=False,
        )

    async def _revalidate_cached_media(self, thread_id: str, attachment_id: str, cache_key: str, path: Path) -> None:
        """Revalidate a disk-cached file off-thread."""
        try:
            data = await run_off_ui(lambda: path.read_bytes())
            detected = await run_off_ui(detect_media_kind, data)
            self._media_detected[cache_key] = detected
            message = next(
                (
                    item
                    for item in self._current_messages
                    if str(item.attachment_id) == attachment_id and not item.unsent
                ),
                None,
            )
            message_kind = (message.attachment_kind or "") if message is not None else ""
            if (
                detected in {"gif", "video"}
                and thread_id == self._selected_id
                and self._media_key_wanted(cache_key)
                and ffmpeg_available()
            ):
                try:
                    duration = await run_off_ui(probe_video_duration, path)
                    self._media_duration[cache_key] = duration
                    poster = poster_cache_path(thread_id, attachment_id)
                    if not poster.exists():
                        await run_off_ui(extract_poster_frame, path, poster)
                    self._media_poster[cache_key] = poster
                    poster.touch()
                except MediaError:
                    pass
            elif (
                (detected == "audio" or message_kind == "audio")
                and thread_id == self._selected_id
                and self._media_key_wanted(cache_key)
                and ffmpeg_available()
            ):
                try:
                    self._media_duration[cache_key] = await run_off_ui(
                        probe_video_duration, path
                    )
                except MediaError:
                    pass
            if detected in {"image", "gif", "video"} or message_kind in {"image", "video"}:
                self._load_media_image_off_thread(
                    cache_key, thread_id=thread_id, attachment_id=attachment_id
                )
            self._refresh_media_item(thread_id, cache_key)
        except Exception:
            self._media_failed.add(cache_key)
            self._media_ready.pop(cache_key, None)
            self._refresh_media_item(thread_id, cache_key)
        finally:
            self._media_revalidating.discard(cache_key)

    def _load_media_image_off_thread(
        self,
        cache_key: str,
        *,
        thread_id: str | None = None,
        attachment_id: str | None = None,
    ) -> None:
        """Decode one wanted display image or poster off the UI thread."""
        path = self._media_ready.get(cache_key)
        thread_id = thread_id or self._selected_id
        if (
            path is None
            or thread_id is None
            or thread_id != self._selected_id
            or not self._media_row_wanted(cache_key)
            or cache_key in self._media_image_loading
            or self._shutting_down
        ):
            return
        self._media_image_loading.add(cache_key)
        self._media_decode_threads[cache_key] = thread_id
        self._media_load_token_counter += 1
        token = self._media_load_token_counter
        self._media_load_tokens[cache_key] = token
        worker = self.run_worker(
            self._do_load_media_image(
                cache_key,
                path,
                thread_id=thread_id,
                attachment_id=attachment_id,
                token=token,
            ),
            name="m-tui-media-image",
            exclusive=False,
            exit_on_error=False,
        )
        self._media_decode_workers[cache_key] = worker

    @staticmethod
    def _decoded_image_size(image: PILImage.Image) -> int:
        return image.width * image.height * len(image.getbands())

    def _store_decoded_image(
        self, cache_key: str, image: PILImage.Image, *, poster: bool
    ) -> None:
        if poster:
            self._media_images.pop(cache_key, None)
            self._media_poster_images[cache_key] = image
            self._media_poster_failed.discard(cache_key)
        else:
            self._media_poster_images.pop(cache_key, None)
            self._media_images[cache_key] = image
        self._media_decoded_bytes[cache_key] = self._decoded_image_size(image)

    def _evict_decoded_images_lru(self, keep_key: str | None = None) -> None:
        """Compatibility name for the shared wanted-aware byte budget."""
        self._evict_decoded_images()

    def _evict_decoded_images(self) -> None:
        """Evict non-wanted decodes, least recently wanted first.

        Photos and posters share one 96 MiB budget. If wanted items alone
        exceed it they are all retained rather than causing an evict/reload
        loop. Disk files remain cached and are never removed here.
        """
        self._evict_reply_thumbs()
        keys = list(dict.fromkeys([*self._media_images, *self._media_poster_images]))
        total = 0
        for cache_key in keys:
            image = self._media_images.get(cache_key) or self._media_poster_images.get(cache_key)
            if image is None:
                continue
            size = self._media_decoded_bytes.get(cache_key)
            if size is None:
                size = self._decoded_image_size(image)
                self._media_decoded_bytes[cache_key] = size
            total += size
        if total <= MAX_DECODED_IMAGE_BYTES:
            return
        protected = self._media_protected_keys()
        candidates = sorted(
            (key for key in keys if key not in protected),
            key=lambda key: (self._media_last_wanted.get(key, 0), key),
        )
        victims: list[str] = []
        for cache_key in candidates:
            if total <= MAX_DECODED_IMAGE_BYTES:
                break
            size = self._media_decoded_bytes.get(cache_key, 0)
            self._media_images.pop(cache_key, None)
            self._media_poster_images.pop(cache_key, None)
            self._media_decoded_bytes.pop(cache_key, None)
            total -= size
            victims.append(cache_key)
        thread_id = self._selected_id
        if thread_id is not None:
            for cache_key in victims:
                self._refresh_media_item(thread_id, cache_key)
        if victims:
            self._prune_sixel_cache()
            self._schedule_malloc_trim()

    def _enter_sixel_fast_scroll(self) -> None:
        """Switch Sixel tiles to instant half-block during active wheel scroll."""
        if not self._sixel_graphics or self._shutting_down:
            return
        self._sixel_fast_scroll = True
        if self._sixel_settle_timer is not None:
            self._sixel_settle_timer.stop()
        self._sixel_settle_timer = self.set_timer(0.11, self._exit_sixel_fast_scroll)

    def _exit_sixel_fast_scroll(self) -> None:
        self._sixel_settle_timer = None
        if not self._sixel_fast_scroll:
            return
        self._sixel_fast_scroll = False
        if self._shutting_down or not self._ui_ready:
            return
        view = self._mounted_conversation()
        if view is None:
            return
        for impl in view.query(_FastSixelImpl):
            if impl.is_mounted:
                impl.refresh(layout=False)

    def _prune_sixel_cache(self) -> None:
        """Drop Sixel band entries whose source PIL image is no longer cached."""
        if not _SIXEL_BAND_CACHE:
            return
        live_ids = {id(img) for img in self._media_images.values()}
        live_ids.update(id(img) for img in self._media_poster_images.values())
        live_ids.update(id(img) for _box, img in self._reply_thumbs.values())
        stale = [key for key in _SIXEL_BAND_CACHE if key[0] not in live_ids]
        for key in stale:
            _SIXEL_BAND_CACHE.pop(key, None)

    def _schedule_malloc_trim(self) -> None:
        """Return freed photo memory to the OS, off the UI thread.

        Rate-limited to one trim per MALLOC_TRIM_INTERVAL seconds; evictions
        that arrive inside the window set a pending flag and arm one trailing
        trim, so the last eviction of a burst is never lost.  Silently
        skipped on non-glibc platforms (see media.malloc_trim).
        """
        if self._shutting_down:
            return
        self._malloc_trim_pending = True
        self._pump_malloc_trim()

    def _pump_malloc_trim(self) -> None:
        if self._shutting_down or not self._malloc_trim_pending:
            return
        task = self._malloc_trim_task
        if task is not None and not task.done():
            return  # a trim is in flight; its done callback re-pumps
        wait = self.MALLOC_TRIM_INTERVAL - (time.monotonic() - self._last_malloc_trim)
        if wait > 0:
            if self._malloc_trim_timer is None:
                self._malloc_trim_timer = self.set_timer(wait, self._on_malloc_trim_timer)
            return
        self._malloc_trim_pending = False
        self._last_malloc_trim = time.monotonic()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        # Keep a reference: a bare create_task result can be collected.
        task = loop.create_task(run_off_ui(malloc_trim))
        self._malloc_trim_task = task
        task.add_done_callback(lambda _t: self._pump_malloc_trim())

    def _on_malloc_trim_timer(self) -> None:
        self._malloc_trim_timer = None
        self._pump_malloc_trim()

    def _media_needed_px(self, cache_key: str) -> tuple[int, int] | None:
        """Pixel box to decode this attachment at: the largest cell box it is
        shown in, times the real cell pixel size, plus headroom.

        Capped at the inline maximum.  Returns None when no cell box is
        known yet (first layout pending); callers then use the inline
        maximum, which is always >= any later needed box.
        """
        boxes = [
            size for key, size in self._media_cell_sizes.items()
            if key[0] == cache_key
        ]
        if not boxes:
            return None
        from textual_image._terminal import get_cell_size

        cell = get_cell_size()
        cells_w = max(b[0] for b in boxes)
        cells_h = max(b[1] for b in boxes)
        width = max(1, round(cells_w * max(1, cell.width) * INLINE_IMAGE_HEADROOM))
        height = max(1, round(cells_h * max(1, cell.height) * INLINE_IMAGE_HEADROOM))
        cap = inline_image_max_px()
        return min(width, cap[0]), min(height, cap[1])

    def _media_stored_too_small(self, cache_key: str) -> bool:
        """True when the stored decode is smaller than its new shown size.

        Fires when the terminal or the shown cell box grew after the decode;
        the caller drops the stored image so it is decoded again.
        """
        box = self._media_decode_box.get(cache_key)
        needed = self._media_needed_px(cache_key)
        if box is None or needed is None:
            return False
        return needed[0] > box[0] or needed[1] > box[1]

    async def _decode_display_image(
        self, path: Path, cache_key: str
    ) -> tuple[PILImage.Image, tuple[int, int]]:
        """Decode one display image off-thread near its shown size.

        At most two decodes run at once; the rest wait their turn (visible
        photos are enqueued first by _recompute_media_wanted).  Returns the
        image and the pixel box it was decoded for, so a later growth of
        the shown size can trigger a re-decode.
        """
        target = self._media_needed_px(cache_key)
        box = target if target is not None else inline_image_max_px()
        async with self._decode_slots:
            if target is not None:
                img = await run_off_ui(
                    load_display_image, path, target[0], target[1]
                )
            else:
                img = await run_off_ui(load_display_image, path)
        return img, box

    async def _do_load_media_image(
        self,
        cache_key: str,
        path: Path,
        *,
        thread_id: str | None = None,
        attachment_id: str | None = None,
        token: int | None = None,
    ) -> None:
        """Decode an image, or obtain and decode a video/GIF poster."""
        thread_id = thread_id or self._selected_id
        detected = self._media_detected.get(cache_key, "image")

        def current() -> bool:
            return bool(
                token is None
                or (
                    self._media_load_tokens.get(cache_key) == token
                    and thread_id == self._selected_id
                    and not self._shutting_down
                )
            )

        try:
            if detected in {"gif", "video"}:
                if not current() or not self._media_row_wanted(cache_key):
                    return
                poster_path = self._media_poster.get(cache_key)
                if poster_path is None and thread_id is not None and attachment_id is not None:
                    if self._media_duration.get(cache_key) is None and ffmpeg_available():
                        try:
                            self._media_duration[cache_key] = await run_off_ui(
                                probe_video_duration, path
                            )
                        except MediaError:
                            pass
                    poster_path = poster_cache_path(thread_id, attachment_id)
                    if not poster_path.exists():
                        await run_off_ui(extract_poster_frame, path, poster_path)
                    self._media_poster[cache_key] = poster_path
                if poster_path is not None and poster_path.exists():
                    try:
                        poster_img, box = await self._decode_display_image(
                            poster_path, cache_key
                        )
                        try:
                            source_size = await run_off_ui(
                                read_display_pixel_size, poster_path
                            )
                        except MediaError:
                            source_size = poster_img.size
                        if current():
                            self._learn_media_pixel_size(cache_key, source_size)
                            self._media_decode_box[cache_key] = box
                            self._store_decoded_image(cache_key, poster_img, poster=True)
                            self._evict_decoded_images()
                    except Exception:
                        if current():
                            self._media_poster_failed.add(cache_key)
            else:
                img, box = await self._decode_display_image(path, cache_key)
                try:
                    source_size = await run_off_ui(read_display_pixel_size, path)
                except MediaError:
                    source_size = img.size
                if current():
                    self._learn_media_pixel_size(cache_key, source_size)
                    self._media_decode_box[cache_key] = box
                    self._store_decoded_image(cache_key, img, poster=False)
                    self._evict_decoded_images()
        except Exception as exc:
            if current():
                if detected in {"gif", "video"}:
                    self._media_poster_failed.add(cache_key)
                else:
                    self._media_failed.add(cache_key)
                    self._media_errors[cache_key] = self._exception_text(exc)
        finally:
            if token is None or self._media_load_tokens.get(cache_key) == token:
                self._media_load_tokens.pop(cache_key, None)
                self._media_image_loading.discard(cache_key)
                self._media_decode_threads.pop(cache_key, None)
                self._media_decode_workers.pop(cache_key, None)
                if thread_id is not None:
                    self._refresh_media_item(thread_id, cache_key)

    def _load_poster_image_off_thread(self, cache_key: str) -> None:
        """Compatibility wrapper; posters use the same decode path/budget."""
        thread_id = self._media_decode_threads.get(cache_key) or self._selected_id
        attachment_id = next(
            (
                str(message.attachment_id)
                for message in self._current_messages
                if message.attachment_id
                and media_cache_key(str(thread_id or ""), str(message.attachment_id)) == cache_key
            ),
            None,
        )
        self._load_media_image_off_thread(
            cache_key, thread_id=thread_id, attachment_id=attachment_id
        )

    async def _do_load_poster_image(self, cache_key: str, poster_path: Path) -> None:
        """Direct poster decode retained for callers of the old helper."""
        thread_id = self._selected_id
        try:
            img = await run_off_ui(load_display_image, poster_path)
            try:
                source_size = await run_off_ui(
                    read_display_pixel_size, poster_path
                )
            except MediaError:
                source_size = img.size
            self._learn_media_pixel_size(cache_key, source_size)
            self._store_decoded_image(cache_key, img, poster=True)
            self._evict_decoded_images()
        except Exception:
            self._media_poster_failed.add(cache_key)
        finally:
            self._media_image_loading.discard(cache_key)
            if thread_id is not None:
                self._refresh_media_item(thread_id, cache_key)

    def _eligible_for_auto_download(self, message: Message) -> bool:
        if not message.attachment_id or message.unsent:
            return False
        kind = message.attachment_kind or "file"
        if kind not in {"image", "video", "audio"}:
            return False
        size = message.attachment_size
        if size and size > MAX_AUTO_DOWNLOAD_BYTES:
            return False
        return True

    def _enqueue_media_download(self, message: Message) -> None:
        thread_id = self._selected_id
        # A view-once photo only ever arrives through open_view_once(), never
        # as a picture the app fetches and caches.
        if thread_id is None or not message.attachment_id or message.view_once:
            return
        cache_key = self._cache_key_for(message)
        if not self._media_key_wanted(cache_key):
            return
        if (
            cache_key in self._media_ready
            or cache_key in self._media_loading
            or cache_key in self._media_failed
        ):
            return
        if self._media_queue_thread != thread_id:
            self._media_queue.clear()
            self._media_queue_thread = thread_id
        entry = (thread_id, str(message.attachment_id), cache_key)
        if entry not in self._media_queue:
            self._media_queue.append(entry)
        if not self._media_worker_running:
            self._media_worker_running = True
            self.run_worker(
                self._run_media_queue(),
                name="m-tui-media-queue",
                exclusive=False,
                exit_on_error=False,
            )

    async def _run_media_queue(self) -> None:
        """Process the media download queue one item at a time.

        keeps entries when a modal is open and resumes after;
        (6c) cleans up stale .downloading files; (6d) keeps bytes in cache
        but does not touch another chat's UI; (6e) no file reads on the UI
        thread.
        """
        try:
            while self._media_queue and not self._shutting_down:
                # If a modal is open, pause and keep entries.
                if self._modal_depth:
                    self._media_worker_paused = True
                    return
                self._media_worker_paused = False
                thread_id, attachment_id, cache_key = self._media_queue.pop(0)
                if self._shutting_down:
                    break
                if thread_id != self._selected_id:
                    continue
                if not self._media_key_wanted(cache_key):
                    continue
                if cache_key in self._media_ready:
                    continue
                message = next(
                    (
                        item for item in self._current_messages
                        if str(item.attachment_id) == attachment_id and not item.unsent
                    ),
                    None,
                )
                if message is not None and media_cache_path(thread_id, attachment_id).exists():
                    self._try_load_from_disk_cache(message, cache_key, "image")
                    continue
                self._media_loading.add(cache_key)
                self._refresh_media_item(thread_id, cache_key)
                error: Exception | None = None
                try:
                    async with self._backend_lock:
                        if (
                            self._shutting_down
                            or thread_id != self._selected_id
                            or not self._media_key_wanted(cache_key)
                        ):
                            continue
                        await self._ensure_started_locked()
                        self._media_download_attempts[cache_key] = (
                            self._media_download_attempts.get(cache_key, 0) + 1
                        )
                        target = media_cache_path(thread_id, attachment_id)
                        tmp = target.with_suffix(".downloading")
                        # Remove stale .downloading from a crash.
                        tmp.unlink(missing_ok=True)
                        await self.backend.download(thread_id, attachment_id, str(tmp))
                    # Read bytes off the UI thread.
                    data = await run_off_ui(lambda: tmp.read_bytes())
                    await run_off_ui(lambda: tmp.unlink(missing_ok=True))
                    # Check the message wasn't unsent during the download.
                    # If it was, discard the result entirely.
                    if thread_id == self._selected_id:
                        msg_still_valid = any(
                            m.attachment_id == attachment_id and not m.unsent
                            for m in self._current_messages
                        )
                        if not msg_still_valid:
                            # Message was unsent or removed during download.
                            continue
                    detected = await run_off_ui(detect_media_kind, data)
                    stored = await run_off_ui(store_in_cache, thread_id, attachment_id, data)
                    # Keep bytes in cache even if chat changed.
                    self._media_detected[cache_key] = detected
                    self._media_ready[cache_key] = stored
                    self._media_errors.pop(cache_key, None)
                    self._media_download_attempts.pop(cache_key, None)
                    self._media_retry_pending.pop(cache_key, None)
                    self._media_manual_retry.discard(cache_key)
                    if (
                        detected in {"gif", "video"}
                        and thread_id == self._selected_id
                        and self._media_key_wanted(cache_key)
                        and ffmpeg_available()
                    ):
                        try:
                            duration = await run_off_ui(probe_video_duration, stored)
                            self._media_duration[cache_key] = duration
                            poster = poster_cache_path(thread_id, attachment_id)
                            await run_off_ui(extract_poster_frame, stored, poster)
                            self._media_poster[cache_key] = poster
                        except Exception:
                            # Poster/duration are nice-to-have; a failure
                            # here must never mark the download as failed.
                            pass
                    elif (
                        (detected == "audio" or (message is not None and (message.attachment_kind or "") == "audio"))
                        and thread_id == self._selected_id
                        and self._media_key_wanted(cache_key)
                        and ffmpeg_available()
                    ):
                        # Voice message: probe the duration only, never a poster.
                        try:
                            self._media_duration[cache_key] = await run_off_ui(
                                probe_video_duration, stored
                            )
                        except Exception:
                            pass
                    # Load only current, wanted media; old-chat results stay
                    # on disk without decoding or repainting the new chat.
                    # Audio and document files are never image-decoded.
                    message_kind = (
                        (message.attachment_kind or "") if message is not None else ""
                    )
                    if detected in {"image", "gif", "video"} or message_kind in {
                        "image",
                        "video",
                    }:
                        self._load_media_image_off_thread(
                            cache_key,
                            thread_id=thread_id,
                            attachment_id=attachment_id,
                        )
                except Exception as exc:
                    error = exc
                finally:
                    self._media_loading.discard(cache_key)
                if self._shutting_down:
                    break
                # Only touch UI if still on the same chat.
                if thread_id != self._selected_id:
                    continue
                if error is not None and cache_key not in self._media_ready:
                    reason = self._exception_text(error)
                    self._media_errors[cache_key] = reason
                    attempts = self._media_download_attempts.get(cache_key, 0)
                    if (
                        _is_unknown_attachment_error(error)
                        and attempts < _MAX_MEDIA_DOWNLOAD_ATTEMPTS
                    ):
                        self._media_retry_pending[cache_key] = (
                            thread_id,
                            attachment_id,
                        )
                        self._media_failed.discard(cache_key)
                    else:
                        self._media_retry_pending.pop(cache_key, None)
                        self._media_failed.add(cache_key)
                    if cache_key in self._media_manual_retry:
                        self._set_status(
                            f"Media download failed: {reason}",
                            tone="error",
                            priority=2,
                            force=True,
                        )
                        self._media_manual_retry.discard(cache_key)
                self._refresh_media_item(thread_id, cache_key)
        finally:
            self._media_worker_running = False
            # Resume if entries remain and no modal is open.
            if self._media_queue and not self._shutting_down and not self._modal_depth:
                self._media_worker_running = True
                self.run_worker(
                    self._run_media_queue(),
                    name="m-tui-media-queue",
                    exclusive=False,
                    exit_on_error=False,
                )

    def _resume_media_queue(self) -> None:
        """Fix 6a: called when a modal closes to resume a paused queue."""
        if (
            self._media_queue
            and not self._media_worker_running
            and not self._shutting_down
            and not self._modal_depth
        ):
            self._media_worker_running = True
            self.run_worker(
                self._run_media_queue(),
                name="m-tui-media-queue",
                exclusive=False,
                exit_on_error=False,
            )

    def _retry_pending_media_after_refresh(
        self,
        thread_id: str,
        messages: list[Message],
    ) -> None:
        """Requeue unknown attachments only after a later message refresh."""
        for cache_key, (pending_thread, attachment_id) in list(
            self._media_retry_pending.items()
        ):
            if pending_thread != thread_id:
                continue
            message = next(
                (
                    item
                    for item in messages
                    if str(item.attachment_id) == attachment_id and not item.unsent
                ),
                None,
            )
            if message is None:
                self._media_retry_pending.pop(cache_key, None)
                self._media_download_attempts.pop(cache_key, None)
                self._media_errors.pop(cache_key, None)
                self._media_manual_retry.discard(cache_key)
                continue
            self._enqueue_media_download(message)

    def _retry_media_download(self, message: Message) -> None:
        thread_id = self._selected_id
        # Same rule as _enqueue_media_download: a view-once photo is never
        # fetched through the media cache, not even on a manual retry.
        if thread_id is None or not message.attachment_id or message.view_once:
            return
        cache_key = self._cache_key_for(message)
        self._media_manual_wanted.add(cache_key)
        self._media_poster_failed.discard(cache_key)
        self._reply_thumb_failed.discard(cache_key)
        widget = self._message_widget_for(message)
        if widget is not None:
            self._media_manual_widgets.add(widget.widget_key)
        if (
            cache_key in self._media_failed
            or cache_key in self._media_retry_pending
        ):
            self._media_download_attempts[cache_key] = 0
        self._media_manual_retry.add(cache_key)
        self._media_errors.pop(cache_key, None)
        self._media_retry_pending.pop(cache_key, None)
        self._media_failed.discard(cache_key)
        if cache_key not in self._media_ready:
            self._try_load_from_disk_cache(
                message, cache_key, message.attachment_kind or "file"
            )
        if cache_key not in self._media_ready:
            self._enqueue_media_download(message)
        self._refresh_media_item(thread_id, cache_key)
        self._schedule_media_cull()

    def _invalidate_media_for_unsent(self, thread_id: str, message: Message) -> None:
        """delete cached media using the PREVIOUS attachment ids."""
        if not message.attachment_id:
            return
        self._close_media_viewer_for_unsent(thread_id, str(message.id))
        cache_key = media_cache_key(thread_id, str(message.attachment_id))
        player = self._inline_player
        if (
            player is not None
            and player.thread_id == thread_id
            and player.cache_key == cache_key
        ):
            self._stop_inline()
        audio = self._audio_player
        if (
            audio is not None
            and audio.thread_id == thread_id
            and audio.cache_key == cache_key
        ):
            self._stop_audio(restore=False)
        delete_cached_media(thread_id, str(message.attachment_id))
        self._media_size_cache.discard(cache_key)
        self._media_learned_sizes.discard(cache_key)
        self._schedule_media_size_flush()
        self._media_ready.pop(cache_key, None)
        self._media_images.pop(cache_key, None)
        self._media_poster.pop(cache_key, None)
        self._media_poster_images.pop(cache_key, None)
        self._media_poster_failed.discard(cache_key)
        self._media_duration.pop(cache_key, None)
        self._media_detected.pop(cache_key, None)
        self._media_failed.discard(cache_key)
        self._media_errors.pop(cache_key, None)
        self._media_download_attempts.pop(cache_key, None)
        self._media_retry_pending.pop(cache_key, None)
        self._media_manual_retry.discard(cache_key)
        self._media_loading.discard(cache_key)
        self._media_image_loading.discard(cache_key)
        self._media_queue[:] = [
            entry for entry in self._media_queue if entry[2] != cache_key
        ]
        self._media_wanted.discard(cache_key)
        self._media_active.discard(cache_key)
        self._media_manual_wanted.discard(cache_key)
        self._media_decoded_bytes.pop(cache_key, None)
        self._media_decode_box.pop(cache_key, None)
        self._media_last_wanted.pop(cache_key, None)
        for item_key in list(self._media_cell_sizes):
            if item_key[0] == cache_key:
                self._media_cell_sizes.pop(item_key, None)
        for item_key in list(self._pending_media_boxes):
            if item_key[0] == cache_key:
                self._pending_media_boxes.pop(item_key, None)
        self._media_displayed = {
            item_key for item_key in self._media_displayed
            if item_key[0] != cache_key
        }
        for widget_key in list(
            self._media_wanted_widgets
            | self._media_active_widgets
            | self._media_manual_widgets
        ):
            if widget_key[:2] == (str(message.id), str(message.attachment_id)):
                self._media_wanted_widgets.discard(widget_key)
                self._media_active_widgets.discard(widget_key)
                self._media_manual_widgets.discard(widget_key)
        self._media_load_tokens.pop(cache_key, None)
        self._reply_thumbs.pop(cache_key, None)
        self._reply_thumb_targets.pop(cache_key, None)
        for box_key in [
            key for key in self._reply_thumb_boxes if key[0] == cache_key
        ]:
            self._reply_thumb_boxes.pop(box_key, None)
        self._reply_thumb_failed.discard(cache_key)
        self._reply_thumb_loading.pop(cache_key, None)
        self._reply_thumb_active.discard(cache_key)
        worker = self._media_decode_workers.pop(cache_key, None)
        if worker is not None:
            worker.cancel()
        self._media_decode_threads.pop(cache_key, None)

    # -- message rendering -------------------------------------------------

    def _refresh_message_render(self, *, force: bool = False) -> None:
        thread_id = self._selected_id
        if thread_id is not None and self._rendered_thread_id == thread_id:
            self._render_messages(
                thread_id, self._current_messages,
                preserve_scroll=True, force=force,
            )
        self._update_shortcuts()

    def _refresh_selection_render(self, previous_cursor_id: str | None) -> None:
        """Repaint only selection-affected rows and their media groups."""
        thread_id = self._selected_id
        cursor_id = (
            self._message_cursor_id
            if self._message_cursor_thread_id == thread_id
            else None
        )
        affected_ids = {previous_cursor_id, cursor_id}
        entries = self._compute_widget_keys(self._current_messages)
        units = compute_media_groups(entries)
        groups: set[MediaGroup] = set()
        for unit in units:
            if not any(str(entries[index][0].id) in affected_ids for index in unit):
                continue
            for index in unit:
                key = entries[index][1]
                widget = self._message_widgets.get(key)
                if widget is None:
                    continue
                if isinstance(widget.parent, MediaGroup):
                    groups.add(widget.parent)
                else:
                    self._update_single(entries, index, cursor_id)
        for group in groups:
            self._reapply_group(group)
        self._rendered_cursor_id = cursor_id
        self._update_shortcuts()

    def _handle_composer_up(self, event: events.Key) -> bool:
        if (
            event.key != "up"
            or self._shutting_down
            or self._modal_depth
            or self._sending
            or self._transferring
            or self._selected_id is None
            or self._rendered_thread_id != self._selected_id
            or self._loading_messages
        ):
            return False
        event.stop()
        event.prevent_default()
        self._select_latest_message()
        return True

    def _select_latest_message(self) -> None:
        """when scrolled up, select the lowest visible message;
        otherwise select the newest."""
        entries = self._compute_widget_keys(self._current_messages)
        units = compute_media_groups(entries)
        nav_units = self._nav_units(entries, units)
        if self._selected_id is None or not nav_units:
            self._set_status(
                "No messages with stable IDs are available to select.",
                tone="busy", priority=1, force=True,
            )
            return
        self._save_draft()
        view = self.query_one("#conversation", ConversationView)
        # Use content_region height; scrollable_content_region can be 0 in
        # headless/test environments before layout settles.
        view_height = view.content_region.height or view.size.height or 24
        scroll_y = view.scroll_offset.y
        # Check if the user has scrolled up from the bottom.  Exact test:
        # a 2-row tolerance would match one wheel notch.
        at_bottom = (
            view.is_pinned or scroll_y >= view.max_scroll_y
        )
        if at_bottom:
            target_entry = nav_units[-1][0]
        else:
            # Find the lowest visible unit.
            target_entry = nav_units[-1][0]  # fallback
            best_y = -1
            for unit in nav_units:
                for entry_index in unit:
                    widget = self._message_widgets.get(entries[entry_index][1])
                    if widget is None:
                        continue
                    widget_y = self._view_region(widget).y
                    if scroll_y <= widget_y < scroll_y + view_height:
                        if widget_y > best_y:
                            best_y = widget_y
                            target_entry = entry_index
                    break
        self._release_history_hold()
        previous_cursor_id = self._message_cursor_id
        target = entries[target_entry]
        self._message_cursor_thread_id = self._selected_id
        self._message_cursor_id = str(target[0].id)
        self._album_cursor[str(target[0].id)] = target[2]
        view.focus()
        self._refresh_selection_render(previous_cursor_id)
        self._scroll_to_message(str(target[0].id))
        original_hint = (
            " g goes to the original;"
            if target[0].reply_to is not None and target[0].reply_to.id
            else ""
        )
        self._set_status(
            "Message selected. Up/Down move; r replies; e reacts; u unsends"
            f" own;{original_hint} Esc keeps the draft.",
            priority=1, force=True,
        )

    def _scroll_to_message(self, message_id: str) -> None:
        """Scroll the selected tile (or first part) into view.

        The target is computed from ``_view_region`` (content coordinates)
        rather than ``widget.scroll_visible``: tiles live inside a
        MediaGroup, whose parent-relative ``virtual_region`` makes
        scroll_visible land one row off.  Any history hold is released so
        culling cannot undo the selection scroll.
        """
        view = self.query_one("#conversation", ConversationView)
        view.release_anchor()
        self._release_history_hold()
        entries = self._compute_widget_keys(self._current_messages)
        units = compute_media_groups(entries)
        selected = self._selected_entry(entries, units)
        widget = None
        if selected is not None:
            widget = self._message_widgets.get(entries[selected[1]][1])
        if (
            widget is None
            and selected is not None
            and self._selected_id is not None
        ):
            self._render_messages(
                self._selected_id,
                self._current_messages,
                preserve_scroll=True,
                force=True,
                window_ensure=entries[selected[1]][1],
            )
            widget = self._message_widgets.get(entries[selected[1]][1])
        if widget is None:
            # Fallback: first widget with this message id.
            for (key_id, _aid, _occ), candidate in self._message_widgets.items():
                if key_id == message_id:
                    widget = candidate
                    break
        if widget is not None:
            self.call_after_refresh(self._scroll_widget_into_view, widget)

    def _scroll_widget_into_view(self, widget) -> None:
        """Scroll ``widget`` fully into view using content coordinates.

        A tile in the first row of a group also brings the group's sender
        line into view when the union fits the viewport.  An item taller
        than the view aligns to its top.
        """
        if self._shutting_down or self._modal_depth:
            return
        view = self._mounted_conversation()
        if view is None:
            return
        region = self._view_region(widget)
        viewport = view.scrollable_content_region.height
        if viewport <= 0:
            viewport = view.content_region.height or view.size.height or 24
        scroll_y = view.scroll_offset.y
        # Already fully visible: leave the view alone (no surprise scroll).
        if scroll_y <= region.y and region.bottom <= scroll_y + viewport:
            return
        # A tile in the first row of a group also brings the group's sender
        # line into view when the union fits the viewport.
        group = widget.parent
        if isinstance(group, MediaGroup) and getattr(widget, "_mg_role", "") == "tile":
            tiles = [t for t in group.tiles.values() if t.is_attached]
            if tiles:
                first_row_y = min(self._view_region(t).y for t in tiles)
                if region.y <= first_row_y:
                    top = self._view_region(group).y
                    if region.bottom - top <= viewport:
                        region = Region(
                            region.x, top, region.width, region.bottom - top
                        )
        if region.height >= viewport:
            target = region.y
        elif region.bottom > scroll_y + viewport:
            target = region.bottom - viewport
        elif region.y < scroll_y:
            target = region.y
        else:
            return
        target = min(max(0, target), max(0, view.max_scroll_y))
        if target == scroll_y:
            return
        # Not flagged as a history adjustment: the caller (_scroll_to_message)
        # already released any hold, so this explicit selection scroll stands.
        view.scroll_to(
            y=target, animate=False, immediate=True,
            release_anchor=False, force=True,
        )

    def _move_message_selection(self, delta: int) -> None:
        """Move to the previous/next message or group, skipping other tiles.

        Entering a group from above selects its first tile; from below its
        last tile.
        """
        entries = self._compute_widget_keys(self._current_messages)
        units = compute_media_groups(entries)
        nav_units = self._nav_units(entries, units)
        selected = self._selected_entry(entries, units)
        if selected is None:
            return
        unit_index, entry_index = selected
        # Find the nav index whose unit contains the selected entry.
        current_nav = None
        for nav_index, nav_unit in enumerate(nav_units):
            if entry_index in nav_unit:
                current_nav = nav_index
                break
        if current_nav is None:
            return
        new_nav = current_nav + delta
        if new_nav >= len(nav_units):
            self._exit_message_selection()
            return
        if new_nav < 0:
            # Up at the oldest message: check near-top, then record input.
            self._maybe_load_history_near_top()
            self._mark_user_scroll_intent(check_selection=False)
            return
        target_unit = nav_units[new_nav]
        # Moving down enters the target from above (first tile); moving up
        # enters it from below (last tile).
        target_entry = target_unit[0] if delta > 0 else target_unit[-1]
        target = entries[target_entry]
        # Selecting a different message releases the history hold.
        previous_cursor_id = self._message_cursor_id
        self._release_history_hold()
        self._message_cursor_id = str(target[0].id)
        self._album_cursor[str(target[0].id)] = target[2]
        if self._selected_id is not None and target[1] not in self._message_widgets:
            self._render_messages(
                self._selected_id,
                self._current_messages,
                preserve_scroll=True,
                force=True,
                window_grow=self.MESSAGE_WINDOW_GROW,
                window_ensure=target[1],
            )
        else:
            self._refresh_selection_render(previous_cursor_id)
        self._scroll_to_message(self._message_cursor_id)

    def _move_album_selection(self, delta: int) -> None:
        """Move between tiles of the selected group, stopping at the ends."""
        if self._message_cursor_id is None:
            return
        entries = self._compute_widget_keys(self._current_messages)
        units = compute_media_groups(entries)
        selected = self._selected_entry(entries, units)
        if selected is None:
            return
        unit_index, entry_index = selected
        unit = units[unit_index]
        if len(unit) < 2:
            return
        position = unit.index(entry_index)
        new_position = position + delta
        if new_position < 0 or new_position >= len(unit):
            return
        target = entries[unit[new_position]]
        previous_cursor_id = self._message_cursor_id
        self._message_cursor_id = str(target[0].id)
        self._album_cursor[str(target[0].id)] = target[2]
        self._refresh_selection_render(previous_cursor_id)
        self._scroll_to_message(self._message_cursor_id)

    def _exit_message_selection(self) -> None:
        thread_id = self._selected_id
        previous_cursor_id = self._message_cursor_id
        self._clear_message_selection()
        self._refresh_selection_render(previous_cursor_id)
        if thread_id is not None and not self._sending and not self._transferring:
            self.query_one("#composer", Input).focus()
        self._set_status("Composer focused; draft preserved.", priority=1, force=True)

    def _jump_to_reply_target(self, message: Message, album_index: int = 0) -> None:
        """Select the quoted attachment (or say why it cannot be shown)."""
        reply_to = message.reply_to
        if reply_to is None:
            return
        originals = [
            item
            for item in self._current_messages
            if reply_to.id and str(item.id) == str(reply_to.id)
        ]
        reason = ""
        if not reply_to.id:
            reason = "The original message is not known for this reply."
        elif not originals:
            reason = (
                "The original message is further back. "
                "Scroll up to load older messages."
            )
        elif any(item.unsent for item in originals):
            reason = "The original message was unsent."
        if reason:
            self._set_status(reason, tone="busy", priority=2, force=True)
            return
        entries = self._compute_widget_keys(self._current_messages)
        target = next(
            (
                entry
                for entry in entries
                if str(entry[0].id) == str(reply_to.id)
                and entry[2] == album_index
            ),
            None,
        )
        if target is None:
            # That part of the album is gone: show the first one instead.
            target = next(
                (entry for entry in entries if str(entry[0].id) == str(reply_to.id)),
                None,
            )
        if target is not None:
            album_index = target[2]
        target_key = target[1] if target is not None else None
        self._save_draft()
        self._release_history_hold()
        # A jump is not a scroll gesture: it must never auto-load history.
        self._user_scroll_intent_at = 0.0
        previous_cursor_id = self._message_cursor_id
        self._message_cursor_thread_id = self._selected_id
        self._message_cursor_id = str(reply_to.id)
        self._album_cursor[str(reply_to.id)] = album_index
        self.query_one("#conversation", ConversationView).focus()
        if (
            self._selected_id is not None
            and (target_key is None or target_key not in self._message_widgets)
        ):
            self._render_messages(
                self._selected_id,
                self._current_messages,
                preserve_scroll=True,
                force=True,
                window_grow=self.MESSAGE_WINDOW_GROW,
                window_ensure=target_key,
            )
        else:
            self._refresh_selection_render(previous_cursor_id)
        self._scroll_to_message(str(reply_to.id))

    def _handle_message_click(
        self,
        widget_key: tuple[str, str, int],
        album_index: int | None = None,
        *,
        chain: int = 1,
        click_target: str = "other",
        reply_index: int = 0,
    ) -> None:
        """Select on every click; double-click only explicit media targets."""
        # The first click of a scroll-triggering chain moves the rows under
        # the pointer; the second lands on whatever is there now and is
        # ignored so the view does not scroll twice.
        if chain > 1 and self._reply_click_chain:
            return
        if chain == 1:
            self._reply_click_chain = click_target == "reply"
        if self._shutting_down or self._modal_depth:
            return
        if self._selected_id is None:
            return
        message_id, _attachment_id, occurrence = widget_key
        if message_id not in self._selectable_message_ids():
            return
        self._save_draft()
        self._release_history_hold()
        previous_cursor_id = self._message_cursor_id
        self._message_cursor_thread_id = self._selected_id
        self._message_cursor_id = message_id
        # Set the active album part to the clicked one.
        self._album_cursor[message_id] = (
            album_index if album_index is not None else occurrence
        )
        self.query_one("#conversation", ConversationView).focus()
        self._refresh_selection_render(previous_cursor_id)
        if (
            click_target == "reply"
            and chain == 1
            and not self.screen.get_selected_text()
        ):
            clicked = next(
                (
                    item
                    for item in self._current_messages
                    if str(item.id) == message_id
                ),
                None,
            )
            if clicked is not None:
                self._jump_to_reply_target(clicked, album_index=reply_index)
            return
        if chain != 2:
            return
        widget = self._message_widgets.get(widget_key)
        if widget is None:
            return
        kind = widget.message.attachment_kind or "file"
        if (
            click_target == "other"
            and view_once_flow.photo_open_mode(widget.message)
        ):
            self.run_worker(
                view_once_flow.open_view_once(
                    self, self._selected_id, widget.message
                ),
                name="m-tui-open-view-once",
                exclusive=False,
                exit_on_error=False,
            )
            return
        if click_target == "media" and kind in {"image", "video"}:
            self.run_worker(
                self._open_selected_media(enlarge=True),
                name="m-tui-open-enlarged-media",
                exclusive=False,
                exit_on_error=False,
            )
        elif click_target == "audio-label" and kind == "audio":
            audio = self._audio_player
            if (
                audio is not None
                and not audio.stopped
                and audio.widget_key == widget_key
            ):
                return  # an active row's icon/bar owns its mouse gestures
            self.run_worker(
                self._open_selected_media(),
                name="m-tui-play-audio",
                exclusive=False,
                exit_on_error=False,
            )

    async def _handle_message_log_key(self, event: events.Key) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or not self.query_one("#conversation", ConversationView).has_focus
        ):
            return
        view = self.query_one("#conversation", ConversationView)
        # PageUp/Home/ctrl+up are user upward movement.  Mark intent so the
        # resulting scroll (via _on_conversation_scroll) is treated as
        # user-caused.  When already at the top the key produces no scroll
        # event, so check near-top directly for that case only; otherwise
        # the scroll event handles it (avoids double-triggering).
        if event.key in {
            "pageup", "pagedown", "home", "end", "ctrl+up", "ctrl+down"
        }:
            if event.key in {"pageup", "home", "ctrl+up"} and view.scroll_offset.y <= 0:
                self._maybe_load_history_near_top()
            if event.key == "end" and self._pending_new_message_count():
                self._jump_to_latest()
            self._mark_user_scroll_intent()
        if event.key in _PASTE_KEYS and self._handle_ctrl_v(event):
            return
        if self._message_cursor_id is None:
            if event.key == "up":
                event.stop()
                event.prevent_default()
                # Up with nothing selected enters message selection; the
                # resulting scroll (if any) is checked for near-top by
                # _on_conversation_scroll.  In an empty chat there is
                # nothing to select, so check directly.
                if not self._current_messages:
                    self._maybe_load_history_near_top()
                    self._mark_user_scroll_intent(check_selection=False)
                else:
                    self._mark_user_scroll_intent(check_selection=False)
                    self._select_latest_message()
            elif event.key == "down":
                # Down with nothing selected returns to the composer.
                event.stop()
                event.prevent_default()
                self._save_draft()
                composer = self.query_one("#composer", Input)
                if not composer.disabled:
                    composer.focus()
            return
        if event.key in {"up", "down"}:
            event.stop()
            event.prevent_default()
            self._move_message_selection(-1 if event.key == "up" else 1)
            self._mark_user_scroll_intent(check_selection=False)
        elif event.key in {"left", "right"}:
            event.stop()
            event.prevent_default()
            # Left/Right seeks the selected playing/paused audio or real
            # video; otherwise it moves between parts of a selected album.
            audio = self._audio_player
            inline = self._inline_player
            cursor_message = self._message_for_cursor()
            cache_key = (
                self._cache_key_for(cursor_message)
                if cursor_message is not None
                else ""
            )
            delta = -5.0 if event.key == "left" else 5.0
            if (
                audio is not None
                and not audio.stopped
                and cursor_message is not None
                and audio.matches(
                    str(self._selected_id or ""),
                    str(cursor_message.id),
                    cache_key,
                )
            ):
                current = audio.position()
                target = max(0.0, current + delta)
                if audio.duration > 0:
                    target = min(target, audio.duration)
                audio.seek_to(target)
                self._refresh_audio_row()
            elif (
                inline is not None
                and not inline.stopped
                and inline.seekable
                and cursor_message is not None
                and inline.matches(
                    str(self._selected_id or ""),
                    str(cursor_message.id),
                    cache_key,
                )
            ):
                inline.seek_to(inline.position() + delta)
                self._refresh_inline_seek_bar(inline)
            else:
                self._move_album_selection(-1 if event.key == "left" else 1)
        elif event.key == "escape":
            event.stop()
            event.prevent_default()
            audio = self._audio_player
            inline = self._inline_player
            active_widget = (
                self._message_widgets.get(audio.widget_key)
                if audio is not None
                else inline.message_widget
                if inline is not None
                else None
            )
            if (
                active_widget is not None
                and active_widget._seek_bar is not None
                and active_widget._seek_bar.dragging
            ):
                active_widget._seek_bar.cancel_drag()
            elif audio is not None:
                # The first Esc stops only playback and preserves selection.
                self._stop_audio()
            elif inline is not None:
                # The first Esc stops only playback and preserves selection.
                self._stop_inline()
            else:
                self._exit_message_selection()
        elif event.key == "enter":
            event.stop()
            event.prevent_default()
            self._exit_message_selection()
        elif event.key == "f":
            event.stop()
            event.prevent_default()
            await self._open_selected_fullscreen()
        elif event.key == "c" and (message := self._message_for_cursor()) is not None and not message.unsent:
            self.copy_to_clipboard(
                self.screen.get_selected_text()
                or view_once_flow.display_text(message)
            )
            self._set_status("Copied.", tone="ok", priority=2, force=True)
        elif event.key == "r":
            event.stop()
            event.prevent_default()
            await self._begin_reply()
        elif event.key == "e":
            event.stop()
            event.prevent_default()
            await self._begin_reaction()
        elif event.key == "u":
            event.stop()
            event.prevent_default()
            await self._begin_unsend()
        elif event.key == "o":
            event.stop()
            event.prevent_default()
            await self._open_selected_media()
        elif event.key == "g":
            message = self._message_for_cursor()
            if message is None or message.reply_to is None:
                return
            event.stop()
            event.prevent_default()
            self._jump_to_reply_target(message)

    async def _open_selected_media(self, *, enlarge: bool = False) -> None:
        """Open the selected item; ``o`` keeps inline video, double-click enlarges."""
        captured = self._action_message("open")
        if captured is None:
            return
        thread_id, message_id, message = captured
        sent_note = _sent_view_once_text(message)
        if sent_note:
            self._set_status(sent_note, tone="busy", priority=1, force=True)
            return
        if view_once_flow.photo_open_mode(message):
            self.run_worker(
                view_once_flow.open_view_once(self, thread_id, message),
                name="m-tui-open-view-once",
                exclusive=False,
                exit_on_error=False,
            )
            return
        if not message.attachment_id:
            self._set_status(
                "The selected message has no attachment.",
                tone="busy", priority=1, force=True,
            )
            return
        kind = message.attachment_kind or "file"

        if kind == "audio":
            await self._toggle_audio(thread_id, message)
            return
        if kind in {"file", ""}:
            self._set_status("Press F5 to save this file.", priority=1, force=True)
            return

        # Resolve the selected tile: for groups this is the tile's own
        # message, so every action hits exactly that photo.
        entries = self._compute_widget_keys(self._current_messages)
        units = compute_media_groups(entries)
        selected = self._selected_entry(entries, units)
        unit = units[selected[0]] if selected is not None else None
        if selected is not None:
            message = entries[selected[1]][0]
            message_id = str(message.id)
        else:
            active_idx = self._album_cursor.get(message_id, 0)
            album_parts = [m for m in self._current_messages if str(m.id) == message_id]
            if album_parts and active_idx < len(album_parts):
                message = album_parts[active_idx]

        cache_key = self._cache_key_for(message)
        self._media_manual_wanted.add(cache_key)
        self._media_poster_failed.discard(cache_key)
        selected_widget = self._message_widget_for(message)
        if selected_widget is not None:
            self._media_manual_widgets.add(selected_widget.widget_key)

        if cache_key in self._media_failed:
            self._retry_media_download(message)
            self._set_status("Retrying download...", tone="busy", priority=1, force=True)
            return
        if cache_key not in self._media_ready:
            self._retry_media_download(message)
            self._set_status("Downloading...", tone="busy", priority=1, force=True)
            return

        if cache_key in self._media_revalidating:
            # A disk cache hit is visible before its asynchronous type probe
            # finishes.  Wait without blocking the UI rather than mistaking a
            # cached GIF for a still photo or a one-shot video.
            self._set_status("Detecting media type...", tone="busy", priority=1, force=True)
            try:
                async with asyncio.timeout(10):
                    while cache_key in self._media_revalidating:
                        await asyncio.sleep(0.05)
            except TimeoutError:
                self._set_status(
                    "Media type detection timed out. Press o to retry.",
                    tone="error", priority=2, force=True,
                )
                return
            if (
                self._shutting_down
                or self._selected_id != thread_id
                or self._message_cursor_id != message_id
            ):
                return
            current = next(
                (
                    item
                    for item in self._current_messages
                    if str(item.id) == str(message.id)
                    and str(item.attachment_id) == str(message.attachment_id)
                    and not item.unsent
                ),
                None,
            )
            if current is None or cache_key not in self._media_ready:
                return
            message = current

        path = self._media_ready[cache_key]
        detected = self._media_detected.get(cache_key, kind)
        if self._modal_depth:
            return

        if detected == "image" and kind == "image":
            if self._media_viewer_opening:
                return
            self._media_viewer_opening = True
            try:
                self._begin_media_viewer(
                    thread_id, message, cache_key, selected_widget
                )
                # Load a larger, viewer-sized decode off-thread from the cache
                # file — do NOT reuse the inline thumbnail.  The initial decode
                # finishes before the modal opens, preserving today's error path.
                self._set_status("Loading full-size photo...", tone="busy", priority=1, force=True)
                image_cache: dict[str, PILImage.Image] = {}
                try:
                    image_cache[cache_key] = await self._load_viewer_photo(
                        thread_id, cache_key
                    )
                except MediaError:
                    # A chat switch during the decode may already have claimed
                    # the viewer state for the new chat; never reset that.
                    if (
                        self._selected_id == thread_id
                        and self._media_viewer_key == cache_key
                    ):
                        self._reset_media_viewer_state()
                        self._set_status(
                            "Photo failed to load. Press o to retry.",
                            tone="error", priority=2, force=True,
                        )
                    return
                if self._shutting_down or self._selected_id != thread_id:
                    return

                position_text = ""
                on_step = None
                if selected is not None and unit is not None and len(unit) >= 2:
                    photos: list[tuple[int, Message, str]] = []
                    for i in unit:
                        item = entries[i][0]
                        if not item.attachment_id or item.unsent:
                            continue
                        item_kind = item.attachment_kind or "file"
                        if item_kind != "image":
                            continue
                        item_key = media_cache_key(thread_id, str(item.attachment_id))
                        if self._media_detected.get(item_key, item_kind) != "image":
                            continue  # skip GIFs and videos
                        photos.append((i, item, item_key))
                    photo_pos = next(
                        (p for p, (i, _m, _k) in enumerate(photos) if i == selected[1]),
                        None,
                    )
                    if photo_pos is not None and len(photos) > 1:
                        position_text = f"{photo_pos + 1}/{len(photos)}"
                        on_step = self._make_viewer_step(
                            thread_id, entries, photos, photo_pos, image_cache
                        )

                async def photo_loader(item_key: str) -> PILImage.Image:
                    image = image_cache.pop(item_key, None)
                    if image is not None:
                        return image
                    return await self._load_viewer_photo(thread_id, item_key)

                await self._push_modal(
                    MediaViewer(
                        kind="photo",
                        item_key=cache_key,
                        photo_loader=photo_loader,
                        position_text=position_text,
                        on_step=on_step,
                        kitty=self._kitty_graphics,
                        sixel=self._sixel_graphics,
                    ),
                    thread_id,
                    lambda result: self._media_viewer_closed(
                        thread_id, message_id, result
                    ),
                )
            finally:
                self._media_viewer_opening = False
        elif detected in {"gif", "video"} or kind == "video":
            if enlarge:
                await self._open_enlarged_video(
                    thread_id, message, path, detected == "gif", selected_widget
                )
            else:
                await self._play_video(
                    thread_id, message_id, path, detected == "gif", message=message
                )
        else:
            self._set_status("Press F5 to save this attachment.", priority=1, force=True)

    def _begin_media_viewer(
        self,
        thread_id: str,
        message: Message,
        cache_key: str,
        widget: MessageWidget | None,
    ) -> None:
        view = self.query_one("#conversation", ConversationView)
        self._media_viewer_scroll = view.scroll_offset
        self._media_viewer_focus = self.focused
        self._media_viewer_key = cache_key
        self._media_viewer_widget = widget.widget_key if widget is not None else None
        self._media_viewer_message_id = str(message.id)
        self._media_viewer_resume_inline = None

    def _reset_media_viewer_state(self) -> None:
        self._media_viewer_key = None
        self._media_viewer_widget = None
        self._media_viewer_message_id = None
        self._media_viewer_resume_inline = None
        self._media_viewer_scroll = None
        self._media_viewer_focus = None

    def _media_widget_key_for_cache(
        self, thread_id: str, cache_key: str
    ) -> tuple[str, str, int] | None:
        for key in self._message_widgets:
            if key[1] and media_cache_key(thread_id, key[1]) == cache_key:
                return key
        return None

    async def _load_viewer_photo(
        self, thread_id: str, cache_key: str
    ) -> PILImage.Image:
        path = self._media_ready.get(cache_key)
        if path is None or not path.exists():
            raise MediaError("Photo file is missing")
        from .media import VIEWER_IMAGE_MAX_PX

        image = await run_off_ui(
            load_display_image,
            path,
            VIEWER_IMAGE_MAX_PX[0],
            VIEWER_IMAGE_MAX_PX[1],
            draft=False,
        )
        try:
            source_size = await run_off_ui(read_display_pixel_size, path)
        except MediaError:
            source_size = image.size
        if self._shutting_down or self._selected_id != thread_id:
            raise MediaError("Photo is no longer available in this chat")
        self._learn_media_pixel_size(cache_key, source_size)
        self._media_viewer_key = cache_key
        widget_key = self._media_widget_key_for_cache(thread_id, cache_key)
        self._media_viewer_widget = widget_key
        widget = self._message_widgets.get(widget_key) if widget_key else None
        if widget is not None:
            self._media_viewer_message_id = str(widget.message.id)
            self._media_manual_widgets.add(widget.widget_key)
        self._media_manual_wanted.add(cache_key)
        self._refresh_media_item(thread_id, cache_key)
        return image

    def _make_viewer_step(
        self,
        thread_id: str,
        entries: list[tuple[Message, tuple[str, str, int], int, int]],
        photos: list[tuple[int, Message, str]],
        start_pos: int,
        image_cache: dict[str, PILImage.Image],
    ) -> Callable[[int], Awaitable[tuple[str, str] | None]]:
        """Closure stepping the shared viewer through a group's photos."""
        state = {"pos": start_pos}

        async def step(delta: int) -> tuple[str, str] | None:
            new_pos = state["pos"] + delta
            if new_pos < 0 or new_pos >= len(photos):
                return None
            if self._shutting_down or self._selected_id != thread_id:
                return None
            entry_index, message, cache_key = photos[new_pos]
            current = next(
                (
                    item
                    for item in self._current_messages
                    if str(item.id) == str(message.id)
                    and str(item.attachment_id) == str(message.attachment_id)
                    and not item.unsent
                ),
                None,
            )
            if current is None or cache_key not in self._media_ready:
                return None
            try:
                image_cache[cache_key] = await self._load_viewer_photo(
                    thread_id, cache_key
                )
            except MediaError:
                return None
            state["pos"] = new_pos
            self._media_viewer_widget = entries[entry_index][1]
            return cache_key, f"{new_pos + 1}/{len(photos)}"

        return step

    async def _open_enlarged_video(
        self,
        thread_id: str,
        message: Message,
        path: Path,
        loop: bool,
        widget: MessageWidget | None,
    ) -> None:
        """Open the modal viewer, or fall back to fullscreen playback.

        Opening awaits (a metadata probe here, a decode for photos) while
        the viewer state is already claimed, so a second open — a
        double-click racing the ``o`` key — must not overwrite that state.
        """
        if self._media_viewer_opening:
            return
        self._media_viewer_opening = True
        try:
            await self._open_enlarged_video_now(thread_id, message, path, loop, widget)
        finally:
            self._media_viewer_opening = False

    async def _open_enlarged_video_now(
        self,
        thread_id: str,
        message: Message,
        path: Path,
        loop: bool,
        widget: MessageWidget | None,
    ) -> None:
        cache_key = media_cache_key(thread_id, str(message.attachment_id))
        can_play_modal = ffmpeg_available()
        # Metadata first: a probe failure must leave any inline playback
        # untouched, so nothing is stopped and no viewer state is claimed
        # until the metadata is in hand.
        metadata = None
        inline = self._inline_player
        if (
            inline is not None
            and not inline.stopped
            and inline.matches(thread_id, str(message.id), cache_key)
        ):
            metadata = inline.metadata
        if can_play_modal and metadata is None:
            try:
                metadata = await run_off_ui(probe_video_metadata, path)
            except MediaError as exc:
                if self._shutting_down or self._selected_id != thread_id:
                    return
                self._set_status(
                    f"Could not read video metadata: {exc}",
                    tone="error",
                    priority=2,
                    force=True,
                )
                return
            if (
                self._shutting_down
                or self._modal_depth
                or self._selected_id != thread_id
            ):
                return

        player = self._inline_player
        position = 0.0
        start_paused = False
        resume_inline = None
        if (
            player is not None
            and not player.stopped
            and player.matches(thread_id, str(message.id), cache_key)
        ):
            position = player.position()
            start_paused = player.paused
            resume_inline = (
                thread_id,
                cache_key,
                player.message_widget.widget_key,
                player.metadata,
                player.loop,
            )
        self._begin_media_viewer(thread_id, message, cache_key, widget)
        self._media_viewer_resume_inline = resume_inline
        # Hand off the clock before the viewer starts its own player: there
        # is never an interval with two audible players for the same item.
        self._stop_inline()
        self._stop_audio()
        if self._use_win_gdi_player() and metadata is not None:
            self._reset_media_viewer_state()
            self._media_duration[cache_key] = metadata.duration
            self._launch_win_gdi_player(
                path, metadata, loop=loop, start_position=position
            )
            return
        if not can_play_modal or metadata is None:
            self._reset_media_viewer_state()
            await self._play_video_fullscreen(
                thread_id,
                str(message.id),
                path,
                loop,
                start_position=position,
            )
            return
        self._media_duration[cache_key] = metadata.duration
        await self._push_modal(
            MediaViewer(
                kind="gif" if loop else "video",
                item_key=cache_key,
                path=path,
                metadata=metadata,
                start_position=position,
                start_paused=start_paused,
                audio_output=self._inline_audio_output,
                audio_available=mpv_available(),
                kitty=self._kitty_graphics,
                sixel=False,
            ),
            thread_id,
            lambda result: self._media_viewer_closed(
                thread_id, str(message.id), result
            ),
        )

    async def _media_viewer_closed(
        self,
        thread_id: str,
        message_id: str,
        result: object,
    ) -> None:
        resume_inline = self._media_viewer_resume_inline
        viewed_key = self._media_viewer_widget
        scroll = self._media_viewer_scroll
        focus = self._media_viewer_focus
        self._reset_media_viewer_state()
        status = self.query_one("#status", Static)
        content = status.content
        status_text = content.plain if isinstance(content, Text) else str(content)
        if status_text == "Loading full-size photo...":
            self._set_status("", force=True)
        self._schedule_media_cull()
        self._gc_mark_dirty()

        if isinstance(result, MediaViewerResult):
            viewed_key = self._media_widget_key_for_cache(
                thread_id, result.item_key
            ) or viewed_key
        if viewed_key is not None:
            # Closing leaves the last viewed tile selected without rebuilding
            # the message list or moving its scroll position.
            widget = self._message_widgets.get(viewed_key)
            if widget is not None and str(widget.message.id):
                previous_cursor_id = self._message_cursor_id
                self._message_cursor_thread_id = thread_id
                self._message_cursor_id = str(widget.message.id)
                self._album_cursor[str(widget.message.id)] = widget._album_index
                message_id = str(widget.message.id)
                self._refresh_selection_render(previous_cursor_id)

        if (
            resume_inline is not None
            and isinstance(result, MediaViewerResult)
            and result.kind in {"video", "gif"}
            and result.item_key == resume_inline[1]
            and self._selected_id == thread_id
        ):
            _thread_id, cache_key, widget_key, metadata, loop = resume_inline
            message = next(
                (
                    item
                    for item in self._current_messages
                    if str(item.id) == widget_key[0]
                    and str(item.attachment_id) == widget_key[1]
                    and not item.unsent
                ),
                None,
            )
            path = self._media_ready.get(cache_key)
            if message is not None and path is not None and path.exists():
                self._start_inline_video(
                    thread_id,
                    message,
                    path,
                    metadata,
                    loop,
                    start_position=result.position,
                    start_paused=not result.was_playing,
                )
        self.call_after_refresh(
            self._restore_media_viewer_state, thread_id, scroll, focus
        )

    def _restore_media_viewer_state(
        self,
        thread_id: str,
        scroll: Offset | None,
        focus: object | None,
    ) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._selected_id != thread_id
        ):
            return
        view = self._mounted_conversation()
        if view is None:
            return
        if scroll is not None:
            view.scroll_to(
                x=scroll.x,
                y=scroll.y,
                animate=False,
                immediate=True,
                release_anchor=False,
                force=True,
            )
        if focus is not None and getattr(focus, "is_mounted", False):
            focus.focus()

    def _close_media_viewer_for_unsent(
        self, thread_id: str, message_id: str
    ) -> None:
        if (
            self._selected_id != thread_id
            or self._media_viewer_message_id != str(message_id)
            or not isinstance(self.screen, MediaViewer)
        ):
            return
        self.screen.action_force_close()
        self._set_status(
            "Message unsent; media viewer closed.",
            tone="busy",
            priority=2,
            force=True,
        )

    def _message_widget_for(self, message: Message) -> MessageWidget | None:
        for key, widget in self._message_widgets.items():
            if key[0] == str(message.id) and key[1] == str(message.attachment_id):
                if widget.message is message or widget.message == message:
                    return widget
        return None

    def _inline_cell_size(self, widget: MessageWidget | None) -> Size:
        poster = widget._image_widget if widget is not None else None
        if poster is not None:
            size = poster.content_region.size
            if size.width > 0 and size.height > 0:
                return Size(size.width, size.height)
            size = poster.outer_size
            if size.width > 0 and size.height > 0:
                return Size(size.width, size.height)
        view = self.query_one("#conversation", ConversationView)
        available = view.content_region.width or view.size.width or 60
        return Size(max(1, min(60, available - 2)), 16)

    @staticmethod
    def _inline_pixel_size(cell_size: Size) -> tuple[int, int]:
        from textual_image._terminal import get_cell_size

        cell = get_cell_size()
        return (
            max(1, cell_size.width * max(1, cell.width)),
            max(1, cell_size.height * max(1, cell.height)),
        )

    @staticmethod
    def _release_inline_height_hold(widget: MessageWidget) -> None:
        if getattr(widget, "_inline_height_hold", False):
            widget.styles.min_height = None
            widget._inline_height_hold = False

    def _stop_inline(
        self, *, restore: bool = True, release_manual: bool = False
    ) -> None:
        self._inline_pending_resize = None
        player = self._inline_player
        if player is None:
            return
        widget = player.message_widget
        if release_manual:
            self._media_manual_wanted.discard(player.cache_key)
            self._media_manual_widgets.discard(widget.widget_key)
        if restore and player.thread_id == self._selected_id:
            item_key = self._media_item_key(player.cache_key, widget.widget_key)
            self._media_displayed.add(item_key)
        self._inline_player = None
        player.stop(restore=restore)
        self._release_inline_height_hold(widget)
        self._sync_message_seek_bar(widget)
        self._update_shortcuts()
        self._schedule_media_cull()
        # Playback closed: the player widget and its poster can be collected.
        self._gc_mark_dirty()

    def _inline_stopped(self, player: InlineVideoController) -> None:
        self._release_inline_height_hold(player.message_widget)
        if self._inline_player is player:
            self._inline_player = None
        self._sync_message_seek_bar(player.message_widget)
        self._update_shortcuts()

    def _inline_failed(self, player: InlineVideoController, message: str) -> None:
        if self._inline_player is player:
            self._set_status(
                f"Inline video stopped: {message}",
                tone="error",
                priority=2,
                force=True,
            )

    def _inline_silent(self, player: InlineVideoController) -> None:
        if self._inline_missing_mpv_notified:
            return
        self._inline_missing_mpv_notified = True
        self._set_status(
            "mpv is not installed; playing video silently.",
            tone="busy",
            priority=1,
            force=True,
        )

    # -- inline audio player ------------------------------------------------

    def _stop_audio(self, *, restore: bool = True) -> None:
        """Stop and reap the audio player; optionally restore its row."""
        player = self._audio_player
        if player is None:
            return
        self._audio_player = None
        if self._audio_timer is not None:
            self._audio_timer.stop()
            self._audio_timer = None
        player.stop()
        if restore and player.thread_id == self._selected_id:
            self._refresh_media_item(player.thread_id, player.cache_key)
        self._update_shortcuts()
        self._schedule_media_cull()
        self._gc_mark_dirty()

    def _sync_audio_timer(self) -> None:
        """Run the 10 Hz row timer only while audio is actually playing."""
        player = self._audio_player
        if player is not None and not player.paused and not player.stopped:
            if self._audio_timer is None:
                self._audio_timer = self.set_interval(0.1, self._audio_tick)
        elif self._audio_timer is not None:
            self._audio_timer.stop()
            self._audio_timer = None

    def _audio_tick(self) -> None:
        if self._shutting_down or self._mounted_conversation() is None:
            return
        player = self._audio_player
        if player is None or player.stopped:
            return
        if player.clock.error:
            message = player.clock.error
            self._stop_audio()
            self._set_status(
                f"Audio playback failed: {message}",
                tone="error", priority=2, force=True,
            )
            return
        if player.clock.ended:
            # End of audio returns to the start state.
            self._stop_audio()
            return
        self._refresh_audio_row()

    def _refresh_audio_row(self) -> None:
        """Repaint only the playing audio row, nothing else."""
        player = self._audio_player
        if player is None or player.stopped or player.thread_id != self._selected_id:
            return
        widget = self._message_widgets.get(player.widget_key)
        if widget is None:
            return
        widget.show_seek_bar(
            player.position(),
            player.duration,
            playing=not player.paused,
            label=player.label,
        )

    async def _toggle_audio(self, thread_id: str, message: Message) -> None:
        """'o' on an audio message: play, pause, resume or restart."""
        cache_key = self._cache_key_for(message)
        player = self._audio_player
        if (
            player is not None
            and not player.stopped
            and player.matches(thread_id, str(message.id), cache_key)
        ):
            if player.clock.ended:
                # Ended playback restarts from the beginning.
                self._stop_audio(restore=False)
            else:
                player.toggle_pause()
                self._sync_audio_timer()
                self._refresh_audio_row()
                self._update_shortcuts()
                return
        if self._use_win_gdi_player():
            try:
                metadata = await run_off_ui(probe_video_metadata, path)
            except MediaError as exc:
                self._set_status(
                    f"Could not read video metadata: {exc}",
                    tone="error",
                    priority=2,
                    force=True,
                )
                return
            self._launch_win_gdi_player(
                path, metadata, loop=loop, start_position=start_position
            )
            return
        if not mpv_available():
            self._set_status(
                "mpv is not installed; audio cannot play here. F5 still saves the file.",
                tone="error", priority=2, force=True,
            )
            return
        if cache_key in self._media_failed:
            self._retry_media_download(message)
            self._set_status(
                "Retrying download...", tone="busy", priority=1, force=True
            )
            return
        if cache_key not in self._media_ready:
            self._retry_media_download(message)
            self._set_status(
                "Downloading audio...", tone="busy", priority=1, force=True
            )
            return
        path = self._media_ready[cache_key]
        duration = self._media_duration.get(cache_key, 0.0)
        if duration <= 0 and ffmpeg_available():
            try:
                duration = await run_off_ui(probe_video_duration, path)
                self._media_duration[cache_key] = duration
            except MediaError:
                duration = 0.0
        widget = self._message_widget_for(message)
        if widget is None:
            self._set_status(
                "The audio message is no longer visible.",
                tone="error", priority=2, force=True,
            )
            return
        # One player at a time: starting audio stops a video/GIF or other audio.
        self._stop_inline()
        self._stop_audio()
        label = audio_label(caption_attachment_name(str(message.text)))
        player = AudioPlayer(
            thread_id=thread_id,
            message_id=str(message.id),
            cache_key=cache_key,
            widget_key=widget.widget_key,
            path=path,
            duration=duration,
            label=label,
            audio_output=self._inline_audio_output,
        )
        self._audio_player = player
        player.start()
        self._sync_audio_timer()
        self._refresh_audio_row()
        self._update_shortcuts()
        self._set_status(
            "Playing audio; o pauses, Esc stops, Left/Right seek 5 s.",
            priority=1, force=True,
        )

    def _start_inline_video(
        self,
        thread_id: str,
        message: Message,
        path: Path,
        metadata,
        loop: bool,
        *,
        start_position: float = 0.0,
        start_paused: bool = False,
    ) -> None:
        widget = self._message_widget_for(message)
        if widget is None:
            self._set_status(
                "The video message is no longer visible.",
                tone="error",
                priority=2,
                force=True,
            )
            return
        self._stop_inline()
        # One player at a time: starting a video stops any audio playback.
        self._stop_audio()
        cache_key = media_cache_key(thread_id, str(message.attachment_id))
        poster_hint = self._media_display_for(
            message, widget_key=widget.widget_key
        )[0] or "▶ video, press o to play"
        measured_size = self._inline_cell_size(widget)
        item_key = self._media_item_key(cache_key, widget.widget_key)
        reserved_size = self._media_cell_sizes.get(item_key) or widget._media_cell_size
        if reserved_size is None or min(reserved_size) <= 0:
            reserved_size = (measured_size.width, measured_size.height)
        cell_size = measured_size
        if metadata.width > 0 and metadata.height > 0:
            pixel_size = (metadata.width, metadata.height)
            self._learn_media_pixel_size(cache_key, pixel_size)
            tile = widget._tile_mode
            max_width = self._media_available_width()
            if tile:
                max_width -= 2 * TILE_PADDING
            desired_size = media_cell_box(
                pixel_size,
                max(1, max_width),
                TILE_HEIGHT if tile else SINGLE_MEDIA_MAX_HEIGHT,
                tile=tile,
            )
            if desired_size[1] > reserved_size[1]:
                scale = reserved_size[1] / desired_size[1]
                cell_size = Size(
                    max(1, round(desired_size[0] * scale)),
                    max(1, reserved_size[1]),
                )
            else:
                cell_size = Size(*desired_size)
            if desired_size != reserved_size:
                self._pending_media_boxes[item_key] = desired_size
                self._schedule_media_box_settle()
        else:
            reserved_size = (measured_size.width, measured_size.height)
        remembered_size = reserved_size
        self._media_cell_sizes[item_key] = remembered_size
        self._media_displayed.add(item_key)
        widget._media_cell_size = remembered_size
        if cell_size.height < remembered_size[1] and not widget._tile_mode:
            height = widget.region.height or widget.virtual_region.height
            if height > 0:
                widget.styles.min_height = height
                widget._inline_height_hold = True
        player = InlineVideoController(
            self,
            widget,
            thread_id=thread_id,
            message_id=str(message.id),
            cache_key=cache_key,
            path=path,
            metadata=metadata,
            loop=loop,
            poster_hint=poster_hint,
            cell_size=cell_size,
            pixel_size=self._inline_pixel_size(cell_size),
            kitty=self._kitty_graphics,
            sixel=False,
            start_position=start_position,
            start_paused=start_paused,
            audio_output=self._inline_audio_output,
            audio_available=mpv_available(),
            on_stop=self._inline_stopped,
            on_error=self._inline_failed,
            on_silent=self._inline_silent,
        )
        self._inline_player = player
        widget.show_inline_player(player.widget, player.hint_text)
        player.start()
        self._refresh_inline_seek_bar(player)
        if not player.stopped and not player.silent_notified:
            self._set_status(
                (
                    "Paused inline; o resumes, Esc stops, f opens full screen."
                    if start_paused
                    else "Playing inline; o pauses, Esc stops, f opens full screen."
                ),
                priority=1,
                force=True,
            )
        self._update_shortcuts()

    async def _play_video(
        self,
        thread_id: str,
        message_id: str,
        path: Path,
        loop: bool,
        *,
        start_position: float = 0.0,
        message: Message | None = None,
    ) -> None:
        """Play inline when ffmpeg exists, otherwise use full-screen mpv."""
        if message is None:
            message = next(
                (m for m in self._current_messages if str(m.id) == str(message_id)),
                None,
            )
        if message is None:
            return
        cache_key = media_cache_key(thread_id, str(message.attachment_id))
        player = self._inline_player
        if (
            player is not None
            and player.matches(thread_id, str(message_id), cache_key)
            and start_position == 0.0
        ):
            player.toggle_pause()
            self._refresh_inline_seek_bar(player)
            self._update_shortcuts()
            return
        if not ffmpeg_available():
            await self._play_video_fullscreen(
                thread_id,
                message_id,
                path,
                loop,
                start_position=start_position,
            )
            return
        try:
            metadata = await run_off_ui(probe_video_metadata, path)
        except MediaError as exc:
            self._set_status(
                f"Could not read video metadata: {exc}",
                tone="error",
                priority=2,
                force=True,
            )
            return
        self._media_duration[cache_key] = metadata.duration
        if self._use_win_gdi_player():
            self._stop_inline()
            self._stop_audio()
            self._launch_win_gdi_player(
                path, metadata, loop=loop, start_position=start_position
            )
            return
        self._start_inline_video(
            thread_id,
            message,
            path,
            metadata,
            loop,
            start_position=start_position,
        )

    async def _open_selected_fullscreen(self) -> None:
        """Open the selected video in mpv at the inline position."""
        captured = self._action_message("full screen")
        if captured is None:
            return
        thread_id, message_id, message = captured
        entries = self._compute_widget_keys(self._current_messages)
        units = compute_media_groups(entries)
        selected = self._selected_entry(entries, units)
        if selected is not None:
            message = entries[selected[1]][0]
            message_id = str(message.id)
        else:
            active_idx = self._album_cursor.get(message_id, 0)
            parts = [m for m in self._current_messages if str(m.id) == message_id]
            if parts and active_idx < len(parts):
                message = parts[active_idx]
        kind = message.attachment_kind or "file"
        cache_key = self._cache_key_for(message)
        detected = self._media_detected.get(cache_key, kind)
        if not (detected in {"gif", "video"} or kind == "video"):
            self._set_status("Full screen is available for videos.", priority=1, force=True)
            return
        if cache_key not in self._media_ready:
            self._set_status("Download the video before playing it.", priority=1, force=True)
            return
        player = self._inline_player
        position = 0.0
        if (
            player is not None
            and player.matches(thread_id, str(message.id), cache_key)
        ):
            position = player.position()
        self._stop_inline()
        await self._play_video_fullscreen(
            thread_id,
            str(message.id),
            self._media_ready[cache_key],
            detected == "gif",
            start_position=position,
        )

    def _restart_inline_after_resize(
        self,
        old_player: InlineVideoController,
        position: float,
        paused: bool,
        generation: int,
    ) -> None:
        if (
            generation != self._inline_resize_generation
            or self._inline_player is not old_player
            or old_player.stopped
        ):
            return
        if self._modal_depth:
            self._inline_pending_resize = (old_player, position, paused, generation)
            return
        message = next(
            (
                m
                for m in self._current_messages
                if str(m.id) == old_player.message_id
                and media_cache_key(old_player.thread_id, str(m.attachment_id))
                == old_player.cache_key
            ),
            None,
        )
        if message is None or self._selected_id != old_player.thread_id:
            self._stop_inline()
            return
        path = old_player.path
        metadata = old_player.metadata
        loop = old_player.loop
        thread_id = old_player.thread_id
        self._stop_inline()
        widget = self._message_widget_for(message)
        if widget is not None and widget._image_widget is not None:
            # The restored poster was pinned to the old player's cell box.
            # Let it auto-size once at the new terminal geometry before the
            # replacement player measures it.
            widget._image_widget.styles.width = "auto"
            widget._image_widget.styles.height = "auto"
            widget._image_widget.refresh(layout=True)
        self.call_after_refresh(
            self._start_inline_after_resize_layout,
            thread_id,
            message,
            path,
            metadata,
            loop,
            position,
            paused,
            generation,
        )

    def _start_inline_after_resize_layout(
        self,
        thread_id: str,
        message: Message,
        path: Path,
        metadata,
        loop: bool,
        position: float,
        paused: bool,
        generation: int,
    ) -> None:
        if (
            generation != self._inline_resize_generation
            or self._inline_player is not None
            or self._selected_id != thread_id
            or self._shutting_down
        ):
            return
        self._start_inline_video(
            thread_id,
            message,
            path,
            metadata,
            loop,
            start_position=position,
            start_paused=paused,
        )

    def _use_win_gdi_player(self) -> bool:
        """Use the ultra-lightweight Win32 GDI 30fps player on interactive Windows."""
        return (
            os.name == "nt"
            and not self.is_headless
            and not self._kitty_graphics
            and ffmpeg_available()
        )

    def _stop_win_gdi_player(self) -> None:
        player = self._win_gdi_player
        self._win_gdi_player = None
        if player is not None:
            try:
                player.stop()
            except Exception:
                pass

    def _launch_win_gdi_player(
        self,
        path: Path,
        metadata,
        *,
        loop: bool,
        start_position: float = 0.0,
    ) -> None:
        from .win_gdi_player import WinGDIPlayer

        self._stop_native_mpv()
        self._stop_win_gdi_player()
        player = WinGDIPlayer(
            path,
            metadata,
            loop=loop,
            start_position=start_position,
            audio_output=self._inline_audio_output,
            audio_available=mpv_available(),
        )
        self._win_gdi_player = player
        try:
            player.start()
        except Exception as exc:
            self._win_gdi_player = None
            self._set_status(
                f"Could not open video window: {exc}",
                tone="error",
                priority=2,
                force=True,
            )
            return
        label = "GIF" if loop else "video"
        self._set_status(
            f"Playing {label}; Space pauses, Left/Right seek, q or Esc closes.",
            priority=1,
            force=True,
        )

    def _use_native_video_window(self) -> bool:
        """Use a native GPU mpv window for video/GIF on interactive Windows."""
        return (
            os.name == "nt"
            and not self.is_headless
            and not self._kitty_graphics
            and mpv_available()
        )

    def _cleanup_native_mpv_dir(self, conf_dir: Path | None) -> None:
        if conf_dir is None:
            return
        try:
            (conf_dir / "mpv-input.conf").unlink(missing_ok=True)
            conf_dir.rmdir()
        except OSError:
            pass

    def _stop_native_mpv(self) -> None:
        task = self._native_mpv_task
        self._native_mpv_task = None
        if task is not None and not task.done():
            task.cancel()
        proc = self._native_mpv_proc
        self._native_mpv_proc = None
        conf_dir = self._native_mpv_conf_dir
        self._native_mpv_conf_dir = None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            except OSError:
                pass
        self._cleanup_native_mpv_dir(conf_dir)

    def _launch_native_mpv(
        self,
        path: Path,
        *,
        loop: bool,
        start_position: float = 0.0,
    ) -> None:
        """Open video/GIF in a smooth hardware-accelerated floating mpv window."""
        import tempfile

        self._stop_native_mpv()
        conf_dir = Path(tempfile.mkdtemp(prefix="m-tui-mpv-"))
        input_conf = write_mpv_input_conf(conf_dir)
        args = build_mpv_args(
            path,
            loop=loop,
            kitty_graphics=False,
            input_conf_path=input_conf,
            start_position=start_position,
            native_window=True,
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.Popen(  # noqa: S603 - argument list, never a shell
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                shell=False,
                creationflags=creationflags,
            )
        except OSError as exc:
            self._cleanup_native_mpv_dir(conf_dir)
            self._set_status(
                f"Could not launch mpv: {exc}",
                tone="error",
                priority=2,
                force=True,
            )
            return
        self._native_mpv_proc = proc
        self._native_mpv_conf_dir = conf_dir
        label = "GIF" if loop else "video"
        self._set_status(
            f"Playing {label} in mpv window; Space pauses, Left/Right seek, q or Esc closes.",
            priority=1,
            force=True,
        )

        async def _watch() -> None:
            try:
                await asyncio.to_thread(proc.wait)
            except asyncio.CancelledError:
                return
            finally:
                if self._native_mpv_proc is proc:
                    self._native_mpv_proc = None
                if self._native_mpv_conf_dir is conf_dir:
                    self._native_mpv_conf_dir = None
                self._cleanup_native_mpv_dir(conf_dir)

        try:
            self._native_mpv_task = asyncio.create_task(_watch())
        except RuntimeError:
            self._native_mpv_task = None

    async def _play_video_fullscreen(
        self,
        thread_id: str,
        message_id: str,
        path: Path,
        loop: bool,
        *,
        start_position: float = 0.0,
    ) -> None:
        """Play video/GIF in mpv with all safety and UX fixes."""
        if self._mounted_conversation() is None:
            return
        if self._use_win_gdi_player():
            try:
                metadata = await run_off_ui(probe_video_metadata, path)
            except MediaError as exc:
                self._set_status(
                    f"Could not read video metadata: {exc}",
                    tone="error",
                    priority=2,
                    force=True,
                )
                return
            self._launch_win_gdi_player(
                path, metadata, loop=loop, start_position=start_position
            )
            return
        if not mpv_available():
            self._set_status(
                "mpv is not installed; cannot play video. Press F5 to save it instead.",
                tone="error", priority=2, force=True,
            )
            return
        if self._use_native_video_window():
            self._launch_native_mpv(path, loop=loop, start_position=start_position)
            return
        # Private input.conf binding ESC and q to quit.
        import tempfile
        conf_dir = Path(tempfile.mkdtemp(prefix="m-tui-mpv-"))
        input_conf = write_mpv_input_conf(conf_dir)
        # GIFs loop; videos don't.
        args = build_mpv_args(
            path, loop=loop, kitty_graphics=self._kitty_graphics,
            input_conf_path=input_conf,
            start_position=start_position,
        )
        # Capture scroll position and focus before suspending.
        view = self.query_one("#conversation", ConversationView)
        saved_scroll = view.scroll_offset
        saved_focus = self.focused
        self._set_status("Playing in mpv; press q or Esc to return.", priority=1, force=True)
        exit_code = 0
        try:
            with self.suspend():
                # No timeout: long videos must not be killed.
                result = subprocess.run(args, check=False)
                exit_code = result.returncode
        except OSError as exc:
            self._set_status(f"Could not launch mpv: {exc}", tone="error", priority=2, force=True)
        finally:
            # Cleanup the private input.conf.
            try:
                input_conf.unlink(missing_ok=True)
                conf_dir.rmdir()
            except OSError:
                pass
        if self._shutting_down:
            return
        # Nonzero exit shows a clear message.
        if exit_code != 0:
            self._set_status(
                f"mpv exited with code {exit_code}; returned to the chat.",
                tone="error", priority=2, force=True,
            )
        # Repaint without recomposing the app: refresh layout and re-send
        # only the image widgets so kitty re-transmits them.
        self.refresh(layout=True)
        self.call_after_refresh(self._restore_after_suspend, thread_id, message_id, saved_scroll, saved_focus)

    def _restore_after_suspend(self, thread_id: str, message_id: str, saved_scroll: Offset, saved_focus: object) -> None:
        """Restore scroll, focus, and re-send image widgets after mpv exits.

        Does NOT recompose the app — only refreshes layout and resets
        existing image slots so their terminal images are re-transmitted.
        """
        if self._shutting_down or self._selected_id != thread_id:
            return
        view = self._mounted_conversation()
        if view is None:
            return
        view.scroll_to(x=saved_scroll.x, y=saved_scroll.y, animate=False)
        # Re-send image widgets so the terminal re-receives the image data.
        self._resend_image_widgets()
        if (
            self._message_cursor_thread_id == thread_id
            and self._message_cursor_id == message_id
            and self._message_for_cursor() is not None
        ):
            view.focus()
        else:
            self.query_one("#composer", Input).focus()

    def _resend_image_widgets(self) -> None:
        """Reprepare existing slots after mpv cleared the terminal."""
        if self._shutting_down or self._mounted_conversation() is None:
            return
        for widget in self._message_widgets.values():
            if widget._inline_widget is not None:
                continue
            slot = widget._image_widget or widget._media_placeholder
            if slot is not None and widget._media_image is not None:
                slot.reset_transmission()
        for host in self._reply_thumb_hosts():
            strip = host._reply_thumb_strip
            if strip is None:
                continue
            for slot in strip.slots:
                if slot._image is not None:
                    slot.reset_transmission()

    def _action_message(self, action: str) -> tuple[str, str, Message] | None:
        thread_id = self._selected_id
        message = self._message_for_cursor()
        if thread_id is None or self._message_cursor_id is None or message is None:
            self._set_status(
                f"Select a message before using {action}.",
                tone="error", priority=2, force=True,
            )
            return None
        if self._sending or self._transferring:
            self._set_status(
                "Another action is already in progress; your draft is safe.",
                tone="busy", priority=1, force=True,
            )
            return None
        if message.unsent:
            self._set_status(
                "Unsent messages are not actionable.",
                tone="busy", priority=1, force=True,
            )
            return None
        return thread_id, str(message.id), message

    def _restore_action_focus(self, thread_id: str, message_id: str) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._sending
            or self._transferring
            or self._selected_id != thread_id
            or self._mounted_conversation() is None
        ):
            return
        if (
            self._message_cursor_thread_id == thread_id
            and self._message_cursor_id == message_id
            and self._message_for_cursor() is not None
        ):
            self.query_one("#conversation", ConversationView).focus()
        else:
            self.query_one("#composer", Input).focus()

    def _conversation_for(self, thread_id: str | None) -> Conversation | None:
        if thread_id is None:
            return None
        for conversation in self._conversations:
            if conversation.id == thread_id:
                return conversation
        return None

    def _title_for(self, thread_id: str) -> str:
        conversation = self._conversation_for(thread_id)
        return str(conversation.title) if conversation is not None else thread_id

    def _set_chat_chrome(self) -> None:
        if not self._ui_ready:
            return
        thread_id = self._selected_id
        title = self._title_for(thread_id) if thread_id is not None else "No conversation open"
        self._update_static_text(
            self.query_one("#chat-title", Static),
            Text(title, style="bold"),
            layout=False,
        )
        composer = self.query_one("#composer", Input)
        placeholder = (
            f"Message {title}" if thread_id is not None else "Select a conversation to reply"
        )
        if composer.placeholder != placeholder:
            composer.placeholder = placeholder
        disabled = self._sending or self._transferring or thread_id is None
        if composer.disabled != disabled:
            composer.disabled = disabled
        chat_open = thread_id is not None
        if self.screen.has_class("chat-open") != chat_open:
            self.screen.set_class(chat_open, "chat-open")
        self._update_shortcuts()

    def _clear_conversation_view(self) -> ConversationView:
        self._stop_inline()
        self._stop_audio(restore=False)
        self._cancel_window_trim()
        self._clear_new_messages()
        self._window_extension_pending = False
        self._window_extension_token += 1
        self._message_window = WindowSlice(0, 0, ())
        view = self.query_one("#conversation", ConversationView)
        self._message_widgets.clear()
        self._media_groups.clear()
        view.remove_children()
        return view

    def _render_welcome(self) -> None:
        view = self._clear_conversation_view()
        view.mount(Static(Text("Select a conversation and press Enter to read it.", style="#86aeb2")))
        view.mount(Static(Text("Nothing is opened automatically.", style="#527a80")))
        self._rendered_thread_id = None
        self._current_messages = []
        self._reply_targets = {}
        self._reply_thumb_targets = {}
        self._clear_message_selection()
        self._rendered_cursor_id = None
        self._update_history_status()

    def _render_loading(self) -> None:
        view = self._clear_conversation_view()
        view.mount(Static(Text("Loading messages...", style="#5eead4")))
        self._rendered_thread_id = None
        self._current_messages = []
        self._reply_targets = {}
        self._reply_thumb_targets = {}
        self._clear_message_selection()
        self._rendered_cursor_id = None
        self._update_history_status()

    def _render_messages(
        self,
        thread_id: str,
        messages: list[Message],
        *,
        preserve_scroll: bool = False,
        force: bool = False,
        window_grow: int = 0,
        window_ensure: tuple[str, str, int] | None = None,
        window_trim: bool = False,
    ) -> None:
        if self._mounted_conversation() is None:
            return
        selection_lost = False
        cursor_id = (
            self._message_cursor_id
            if self._message_cursor_thread_id == thread_id
            else None
        )
        if self._message_cursor_thread_id is not None and cursor_id is None:
            self._clear_message_selection()
            selection_lost = True
        elif cursor_id is not None and not any(m.id == cursor_id for m in messages):
            self._clear_message_selection()
            cursor_id = None
            selection_lost = True
        same_thread = self._rendered_thread_id == thread_id
        if (
            not force
            and not (window_grow or window_ensure is not None or window_trim)
            and same_thread
            and messages == self._current_messages
            and cursor_id == self._rendered_cursor_id
        ):
            # Even on an early return, a history hold must be re-applied:
            # photos loading above change virtual_size without a render.
            if thread_id in self._history_hold:
                self.call_after_refresh(self._apply_history_hold, thread_id)
            return
        if (
            not force
            and not (window_grow or window_ensure is not None or window_trim)
            and not selection_lost
            and same_thread
            and cursor_id == self._rendered_cursor_id
            and self._append_plain_messages(
                thread_id, messages, cursor_id, preserve_scroll=preserve_scroll
            )
        ):
            return
        # Widgets are built before _current_messages is assigned, so the
        # reply target index must be ready here.
        self._index_reply_targets(messages)
        view = self.query_one("#conversation", ConversationView)
        scroll_offset = view.scroll_offset if preserve_scroll and same_thread else None
        # detect if user is at the bottom before re-render.  Exact test:
        # a 2-row tolerance would match one wheel notch and snap back.
        was_at_bottom = False
        if same_thread and preserve_scroll:
            was_at_bottom = not self._selection_owns_scroll() and (
                view.is_pinned
                or view.scroll_offset.y >= view.max_scroll_y
            )

        if thread_id in self._history_hold:
            self._mark_history_paint_pending(thread_id)
        full_entries = self._compute_widget_keys(messages)
        full_units = compute_media_groups(full_entries)
        full_keys = [key for _, key, _, _ in full_entries]
        previous_window = (
            self._message_window if same_thread else WindowSlice(0, 0, ())
        )
        viewport_rows = (
            view.scrollable_content_region.height
            or view.content_region.height
            or view.size.height
            or 24
        )
        if window_trim:
            window = trim_window(
                full_keys,
                full_units,
                previous_window,
                target=self.MESSAGE_WINDOW_TRIM_TARGET,
                threshold=self.MESSAGE_WINDOW_TRIM_THRESHOLD,
                minimum=self.MESSAGE_WINDOW_MINIMUM,
                viewport_rows=viewport_rows,
            )
        elif window_grow or window_ensure is not None:
            window = grow_window(
                full_keys,
                full_units,
                previous_window,
                amount=window_grow,
                ensure=window_ensure,
                minimum=self.MESSAGE_WINDOW_MINIMUM,
                viewport_rows=viewport_rows,
            )
        else:
            window = reconcile_window(
                full_keys,
                full_units,
                previous_window,
                minimum=self.MESSAGE_WINDOW_MINIMUM,
                viewport_rows=viewport_rows,
            )
        entries = full_entries[window.start:window.end]
        context_start = max(0, window.start - 1)
        slice_timings = message_timings(list(messages[context_start:window.end]))
        timings = slice_timings[window.start - context_start :]
        units = [
            [entry_index - window.start for entry_index in unit]
            for unit in units_for_window(full_units, window)
        ]
        desired_keys = [key for _, key, _, _ in entries]
        player = self._inline_player
        if player is not None and (
            not same_thread
            or not any(
                key[0] == player.message_id
                and media_cache_key(thread_id, key[1]) == player.cache_key
                for key in full_keys
            )
        ):
            self._stop_inline()
        audio = self._audio_player
        if audio is not None and (
            not same_thread
            or not any(
                key[0] == audio.message_id
                and media_cache_key(thread_id, key[1]) == audio.cache_key
                for key in full_keys
            )
        ):
            self._stop_audio(restore=False)

        if not same_thread:
            self._message_widgets.clear()
            self._media_groups.clear()
            view.remove_children()
            if not messages:
                view.mount(Static(Text("No messages yet. Say hello.", style="#86aeb2")))

        desired_mode: dict[tuple[str, str, int], str] = {}
        unit_of_key: dict[tuple[str, str, int], int] = {}
        for unit_index, unit in enumerate(units):
            mode = "tile" if len(unit) >= 2 else "single"
            for entry_index in unit:
                key = entries[entry_index][1]
                desired_mode[key] = mode
                unit_of_key[key] = unit_index
        group_units = [ui for ui, unit in enumerate(units) if len(unit) >= 2]

        matched: dict[int, MediaGroup] = {}
        if same_thread:
            used: set[int] = set()
            for unit_index in group_units:
                keys = {entries[i][1] for i in units[unit_index]}
                best: MediaGroup | None = None
                best_overlap = 0
                for group in self._media_groups:
                    if id(group) in used:
                        continue
                    overlap = len(keys & set(group.tile_keys))
                    if overlap > best_overlap:
                        best, best_overlap = group, overlap
                if best is not None:
                    matched[unit_index] = best
                    used.add(id(best))
            # Drop groups that no longer match any desired group.
            for group in list(self._media_groups):
                if id(group) in used:
                    continue
                for key in group.tile_keys:
                    widget = self._message_widgets.pop(key, None)
                    if widget is not None:
                        widget.remove()
                group.tile_keys = []
                group.tiles.clear()
                group.remove()
            self._media_groups = [g for g in self._media_groups if id(g) in used]

            # Remove stale widgets and widgets in the wrong mode or parent.
            for key, widget in list(self._message_widgets.items()):
                mode = desired_mode.get(key)
                if mode is None:
                    self._message_widgets.pop(key, None)
                    widget.remove()
                    continue
                parent_group = (
                    widget.parent if isinstance(widget.parent, MediaGroup) else None
                )
                if mode == "single" and parent_group is not None:
                    self._message_widgets.pop(key, None)
                    if key in parent_group.tile_keys:
                        parent_group.tile_keys.remove(key)
                    parent_group.tiles.pop(key, None)
                    widget.remove()
                elif mode == "tile":
                    group = matched.get(unit_of_key[key])
                    if parent_group is not group:
                        self._message_widgets.pop(key, None)
                        if parent_group is not None:
                            if key in parent_group.tile_keys:
                                parent_group.tile_keys.remove(key)
                            parent_group.tiles.pop(key, None)
                        widget.remove()

            # Remove any non-message placeholder (e.g. "No messages yet.
            # Say hello.") now that real messages exist in this thread.
            if messages:
                for child in list(view.children):
                    if isinstance(child, Static) and not isinstance(child, MessageWidget):
                        child.remove()

        ordered_tops: list[Widget] = []
        pending_groups: list[tuple[MediaGroup, list[int]]] = []
        for unit_index, unit in enumerate(units):
            if len(unit) >= 2:
                group = matched.get(unit_index)
                if group is None:
                    group = MediaGroup()
                    self._media_groups.append(group)
                top: Widget = group
                pending_groups.append((group, unit))
            else:
                top = self._update_single(entries, unit[0], cursor_id, timings[unit[0]])
            ordered_tops.append(top)

        new_tops = [top for top in ordered_tops if top.parent is not view]
        with self.batch_update():
            if new_tops:
                view.mount(*new_tops)
            ordered_top_ids = {id(top) for top in ordered_tops}
            current_tops = [
                child for child in view.children if id(child) in ordered_top_ids
            ]
            if current_tops != ordered_tops and ordered_tops:
                last = ordered_tops[-1]
                if view.children and view.children[-1] is not last:
                    view.move_child(last, after=view.children[-1])
                anchor = last
                for top in reversed(ordered_tops[:-1]):
                    view.move_child(top, before=anchor)
                    anchor = top
            # Fill groups only after they are mounted: mounting first makes
            # is_attached true synchronously, so applies never run stale.
            for group, unit in pending_groups:
                self._apply_group(
                    group, thread_id, entries, unit, cursor_id, view, timings
                )

        # Keep diagnostic and navigation iteration in visual order without
        # replacing any widget or group instance.
        if list(self._message_widgets) != desired_keys:
            ordered_widgets = [
                (key, self._message_widgets[key])
                for key in desired_keys
                if key in self._message_widgets
            ]
            self._message_widgets.clear()
            self._message_widgets.update(ordered_widgets)
        self._media_groups[:] = [group for group, _unit in pending_groups]
        self._message_window = window
        self._current_messages = list(messages)
        self._rendered_thread_id = thread_id
        self._rendered_cursor_id = cursor_id
        self._update_shortcuts()
        self._update_history_status()
        if selection_lost:
            if view.has_focus or (self._selected_id is not None and self.focused is None):
                self.call_after_refresh(self._restore_composer_focus, thread_id)
        if scroll_offset is None:
            self.call_after_refresh(self._scroll_to_end, thread_id)
        elif was_at_bottom:
            # stay at bottom as pictures load and grow.
            self.call_after_refresh(self._scroll_to_end, thread_id)
        elif thread_id in self._history_hold:
            # A history hold is active: keep the held widget at its row
            # instead of restoring the old offset (which would be wrong
            # after prepending, and again after photos load above).
            self.call_after_refresh(self._apply_history_hold, thread_id)
        else:
            self.call_after_refresh(self._restore_message_scroll, thread_id, scroll_offset)
        self.call_after_refresh(self._schedule_media_cull)

    def _append_plain_messages(
        self,
        thread_id: str,
        messages: list[Message],
        cursor_id: str | None,
        *,
        preserve_scroll: bool,
    ) -> bool:
        """Mount only plain messages appended to an unchanged prefix."""
        old_messages = self._current_messages
        added = messages[len(old_messages):]
        if (
            self._rendered_thread_id != thread_id
            or self._message_window.start > 0
            or len(self._message_window.keys) != len(old_messages)
            or thread_id in self._history_hold
            or not old_messages
            or not added
            or messages[:len(old_messages)] != old_messages
        ):
            return False
        old_ids = {str(message.id) for message in old_messages}
        added_ids = [str(message.id) for message in added]
        if (
            any(not message.id or message.attachment_id for message in added)
            or len(set(added_ids)) != len(added_ids)
            or old_ids.intersection(added_ids)
        ):
            return False

        view = self.query_one("#conversation", ConversationView)
        scroll_offset = view.scroll_offset if preserve_scroll else None
        was_at_bottom = preserve_scroll and not self._selection_owns_scroll() and (
            view.is_pinned or view.scroll_offset.y >= view.max_scroll_y
        )
        previous_top = view.children[-1] if view.children else None
        added_widgets: list[MessageWidget] = []
        added_timings = message_timings(messages[len(old_messages) - 1:])[1:]
        for offset, message in enumerate(added):
            key = (str(message.id), "", 0)
            widget = self._build_message_widget(
                message, cursor_id, key, timing=added_timings[offset]
            )
            self._message_widgets[key] = widget
            added_widgets.append(widget)
        with self.batch_update():
            if previous_top is not None:
                view.mount(*added_widgets, after=previous_top)
            else:
                view.mount(*added_widgets, before=0)
        self._message_window = WindowSlice(
            0,
            len(messages),
            tuple(self._message_window.keys)
            + tuple(widget.widget_key for widget in added_widgets),
        )

        self._current_messages = list(messages)
        self._rendered_thread_id = thread_id
        self._rendered_cursor_id = cursor_id
        self._update_shortcuts()
        self._update_history_status()
        if scroll_offset is None or was_at_bottom:
            self.call_after_refresh(self._scroll_to_end, thread_id)
        elif thread_id in self._history_hold:
            self.call_after_refresh(self._apply_history_hold, thread_id)
        else:
            self.call_after_refresh(self._restore_message_scroll, thread_id, scroll_offset)
        if any(message.attachment_id for message in messages):
            self.call_after_refresh(self._schedule_media_cull)
        return True

    def _update_single(
        self,
        entries: list[tuple[Message, tuple[str, str, int], int, int]],
        entry_index: int,
        cursor_id: str | None,
        timing: MessageTiming | None = None,
    ) -> MessageWidget:
        """Update or create the standalone widget for one entry."""
        msg, key, album_idx, album_size = entries[entry_index]
        media_text, media_image, media_kind, cell_size = (
            self._media_display_for_widget(msg, key)
        )
        selected = bool(msg.id) and str(msg.id) == cursor_id
        active_idx = self._album_cursor.get(str(msg.id), 0)
        is_active = selected and album_idx == active_idx
        existing = self._message_widgets.get(key)
        if existing is not None and not isinstance(existing.parent, MediaGroup):
            self._sync_reply_row(existing, msg)
            existing.update(
                msg, selected=selected,
                album_index=album_idx, album_size=album_size,
                media_text=media_text, media_image=media_image,
                media_kind=media_kind, media_cell_size=cell_size,
                timing=timing,
            )
            existing.set_album_active(is_active)
            return existing
        widget = self._build_message_widget(
            msg, cursor_id, key, album_idx, album_size, timing=timing
        )
        widget.set_album_active(is_active)
        self._message_widgets[key] = widget
        return widget

    def _make_tile(self, spec: TileSpec) -> MessageWidget:
        return MessageWidget(
            spec.message,
            widget_key=spec.key,
            selected=spec.selected,
            album_index=spec.album_index,
            album_size=spec.album_size,
            media_text=spec.media_text,
            media_image=spec.media_image,
            media_kind=spec.media_kind,
            media_cell_size=spec.box,
            tile_mode=True,
        )

    def _apply_group(
        self,
        group: MediaGroup,
        thread_id: str,
        entries: list[tuple[Message, tuple[str, str, int], int, int]],
        unit: list[int],
        cursor_id: str | None,
        view: ConversationView,
        timings: list[MessageTiming] | None = None,
    ) -> None:
        """Recompute one group's tiles and apply them in place."""
        available = max(
            1, (view.content_region.width or view.size.width or self._width or 60) - 2
        )
        album_index = self._album_cursor.get(cursor_id, 0) if cursor_id else 0
        specs: list[TileSpec] = []
        for entry_index in unit:
            msg, key, aidx, asize = entries[entry_index]
            media_text, media_image, media_kind, box = (
                self._media_display_for_widget(
                    msg, key, tile=True, available=available
                )
            )
            selected = (
                bool(msg.id) and str(msg.id) == cursor_id and aidx == album_index
            )
            if box is None:
                box = (TILE_DEFAULT_WIDTH, TILE_HEIGHT)
            specs.append(
                TileSpec(
                    key=key,
                    message=msg,
                    album_index=aidx,
                    album_size=asize,
                    selected=selected,
                    media_text=media_text,
                    media_image=media_image,
                    media_kind=media_kind,
                    box=box,
                )
            )
        first_index = unit[0]
        first = entries[first_index][0]
        timing = (
            timings[first_index]
            if timings is not None
            else self._entry_timing(entries, first_index)
        )
        quote = None
        if first.reply_to is not None:
            quote = self._reply_quote_text(first.reply_to)
        group.set_reply_thumb(self._reply_thumb_for(first))
        group.apply(
            specs,
            header=self._group_header_text(first, timing),
            quote=quote,
            counter=group_counter_text(specs),
            widgets=self._message_widgets,
            make_tile=self._make_tile,
        )
        self._push_reply_images(group, visible=group._reply_thumb_visible)

    def _reapply_group(self, group: MediaGroup) -> None:
        """Re-apply a group after its media state changed (load, cull, resize)."""
        thread_id = self._selected_id
        if (
            thread_id is None
            or self._rendered_thread_id != thread_id
            or self._mounted_conversation() is None
        ):
            return
        entries = self._compute_widget_keys(self._current_messages)
        units = compute_media_groups(entries)
        keys = set(group.tile_keys)
        if not keys:
            return
        cursor_id = (
            self._message_cursor_id
            if self._message_cursor_thread_id == thread_id
            else None
        )
        view = self._mounted_conversation()
        if view is None:
            return
        for unit in units:
            if len(unit) < 2:
                continue
            if keys & {entries[i][1] for i in unit}:
                self._apply_group(group, thread_id, entries, unit, cursor_id, view)
                return

    def _build_message_widget(
        self,
        message: Message,
        cursor_id: str | None,
        widget_key: tuple[str, str, int],
        album_index: int = 0,
        album_size: int = 1,
        timing: MessageTiming | None = None,
    ) -> MessageWidget:
        media_text, media_image, media_kind, cell_size = (
            self._media_display_for_widget(message, widget_key)
        )
        active_album_idx = self._album_cursor.get(str(message.id), 0)
        spec = self._reply_thumb_for(message)
        reply_to = message.reply_to
        if timing is None:
            timing = MessageTiming(time_text=local_time_text(message.timestamp_ms))
        return MessageWidget(
            message,
            widget_key=widget_key,
            selected=bool(message.id) and str(message.id) == cursor_id,
            album_index=album_index,
            album_size=album_size,
            media_text=media_text,
            media_image=media_image,
            media_kind=media_kind,
            media_cell_size=cell_size,
            reply_thumb=spec,
            reply_text=(
                self._reply_quote_text(reply_to) if reply_to is not None else None
            ),
            timing=timing,
        )

    @staticmethod
    def _entry_timing(
        entries: list[tuple[Message, tuple[str, str, int], int, int]],
        entry_index: int,
    ) -> MessageTiming:
        """Timing for one entry, using the row before it for day and run.

        Keep the first day's separator when an album refreshes during playback.
        """
        message = entries[entry_index][0]
        if entry_index == 0:
            return message_timings([message])[0]
        return message_timings([entries[entry_index - 1][0], message])[-1]

    def _compute_widget_keys(
        self, messages: list[Message]
    ) -> list[tuple[Message, tuple[str, str, int], int, int]]:
        """compute (message, widget_key, album_index, album_size) for each.

        Messages sharing the same id form an album; each attachment gets its
        own widget keyed by (id, attachment_id, occurrence).
        """
        result: list[tuple[Message, tuple[str, str, int], int, int]] = []
        # Group by message id to compute album sizes.
        id_counts: dict[str, int] = {}
        for m in messages:
            mid = str(m.id)
            id_counts[mid] = id_counts.get(mid, 0) + 1
        id_seen: dict[str, int] = {}
        att_seen: dict[tuple[str, str], int] = {}
        for m in messages:
            mid = str(m.id)
            aid = str(m.attachment_id)
            idx = id_seen.get(mid, 0)
            id_seen[mid] = idx + 1
            occ_key = (mid, aid)
            occ = att_seen.get(occ_key, 0)
            att_seen[occ_key] = occ + 1
            album_size = id_counts[mid]
            widget_key = (mid, aid, occ)
            result.append((m, widget_key, idx, album_size))
        return result

    # -- media group helpers ------------------------------------------------

    def _view_region(self, widget) -> Region:
        """Widget region in the conversation view's scroll content coordinates.

        ``virtual_region`` is relative to the immediate parent; tiles live
        inside a MediaGroup, so accumulate offsets up to the scroll view.
        """
        region = widget.virtual_region
        node = widget.parent
        while node is not None and not isinstance(node, ConversationView):
            region = region.translate(node.virtual_region.offset)
            node = node.parent
        return region

    def _group_header_text(
        self, message: Message, timing: MessageTiming | None = None
    ) -> Text:
        """One sender line for a group, with any real caption text once.

        A new day opens above the sender line, inside the same header row, so
        a group needs no extra widget to carry its separator.
        """
        if timing is None:
            timing = MessageTiming(time_text=local_time_text(message.timestamp_ms))
        line = Text()
        if timing.date_separator:
            line.append(timing.date_separator, style="dim #86aeb2")
            line.append("\n")
        line.append_text(
            sender_line(
                message,
                show_sender=timing.show_sender,
                time_text=timing.time_text,
            )
        )
        text = view_once_flow.display_text(message)
        kind = message.attachment_kind or "file"
        if message.attachment_id and _is_generated_caption(text, kind):
            text = ""
        if text:
            line.append("  ")
            line.append(text)
        return line

    # -- arrivals while reading above the newest message ---------------------

    def _pending_new_message_count(self) -> int:
        if self._selected_id is None:
            return 0
        return len(self._new_message_ids.get(self._selected_id, ()))

    def _reading_at_bottom(self, view: ConversationView) -> bool:
        return view.is_pinned or view.scroll_offset.y >= view.max_scroll_y

    def _note_new_messages(self, thread_id: str, messages: list[Message]) -> None:
        if self._shutting_down or self._modal_depth:
            return
        if self._rendered_thread_id != thread_id or self._selected_id != thread_id:
            return
        previous = self._current_messages
        if not previous or not messages:
            return
        view = self._mounted_conversation()
        if view is None:
            return
        if self._reading_at_bottom(view):
            if self._new_message_ids:
                self._new_message_ids.clear()
            return
        known = {message.id for message in previous if message.id}
        if not any(message.id in known for message in messages):
            return
        tail_start = 0
        for index, message in enumerate(messages):
            if message.id in known:
                tail_start = index + 1
        pending = self._new_message_ids.setdefault(thread_id, [])
        for message in messages[tail_start:]:
            if len(pending) >= self.NEW_MESSAGE_ID_LIMIT:
                return
            if not message.id or message.from_me:
                continue
            if message.id in known or message.id in pending:
                continue
            pending.append(message.id)

    def _sync_new_messages_button(self) -> None:
        if not self._ui_ready or self._shutting_down:
            return
        try:
            button = self.query_one("#new-messages", NewMessagesButton)
        except NoMatches:
            return
        count = self._pending_new_message_count()
        if count == button.count:
            return
        button.set_count(count)
        self._update_shortcuts()

    def _clear_new_messages(self) -> None:
        if not self._new_message_ids:
            return
        self._new_message_ids.clear()
        self._sync_new_messages_button()

    def _ensure_newest_message(self, thread_id: str) -> None:
        if self._rendered_thread_id != thread_id or not self._current_messages:
            return
        entries = self._compute_widget_keys(self._current_messages)
        if not entries:
            return
        if self._message_window.end >= len(entries):
            return
        self._render_messages(
            thread_id,
            self._current_messages,
            preserve_scroll=True,
            force=True,
            window_ensure=entries[-1][1],
        )

    def _jump_to_latest(self) -> None:
        thread_id = self._selected_id
        if thread_id is None or self._shutting_down or self._modal_depth:
            return
        self._clear_new_messages()
        self._release_history_hold()
        if self._mounted_conversation() is None:
            return
        newest = self._current_messages[-1].id if self._current_messages else None
        if self._selection_owns_scroll() and self._message_cursor_id != newest:
            previous = self._message_cursor_id
            self._clear_message_selection()
            self._refresh_selection_render(previous)
        self._ensure_newest_message(thread_id)
        self._scroll_to_end(thread_id)
        self.call_after_refresh(self._scroll_to_end, thread_id)

    def action_latest(self) -> None:
        """Ctrl+End reaches the newest message from anywhere in the chat."""
        self._jump_to_latest()

    def _selected_entry(
        self,
        entries: list[tuple[Message, tuple[str, str, int], int, int]],
        units: list[list[int]],
    ) -> tuple[int, int] | None:
        """(unit index, entry index) of the selected tile, if any."""
        cursor = self._message_cursor_id
        if cursor is None or self._message_cursor_thread_id != self._selected_id:
            return None
        album_index = self._album_cursor.get(cursor, 0)
        fallback: tuple[int, int] | None = None
        for unit_index, unit in enumerate(units):
            for entry_index in unit:
                message = entries[entry_index][0]
                if str(message.id) != cursor:
                    continue
                if fallback is None:
                    fallback = (unit_index, entry_index)
                if entries[entry_index][2] == album_index:
                    return unit_index, entry_index
        return fallback

    def _nav_units(
        self,
        entries: list[tuple[Message, tuple[str, str, int], int, int]],
        units: list[list[int]],
    ) -> list[list[int]]:
        """Units that can take the selection (they contain a message id)."""
        result = []
        for unit in units:
            selectable = [i for i in unit if str(entries[i][0].id)]
            if selectable:
                result.append(selectable)
        return result

    def _scroll_to_end(self, thread_id: str) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._rendered_thread_id != thread_id
        ):
            return
        view = self._mounted_conversation()
        if view is None:
            return
        # Anchoring keeps the newest message in view while pictures load and grow.
        view.anchor()
        if self._selected_id == thread_id:
            self._schedule_window_trim(thread_id)

    def _restore_message_scroll(self, thread_id: str, offset: Offset) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._rendered_thread_id != thread_id
        ):
            return
        if self._selection_owns_scroll():
            # The offset was captured before the selection scroll ran;
            # restoring it would undo that scroll (scroll_to defers the
            # actual move by another refresh when immediate is False).
            return
        view = self._mounted_conversation()
        if view is None:
            return
        view.scroll_to(
            x=offset.x, y=offset.y, animate=False,
        )

    def _render_load_error(self, thread_id: str, exc: Exception) -> None:
        if self._rendered_thread_id == thread_id:
            return
        view = self._clear_conversation_view()
        view.mount(Static(Text("Could not load messages.", style="bold #fda4af")))
        view.mount(Static(Text(self._exception_text(exc))))
        view.mount(Static(Text("Press Ctrl+r to retry or Esc to go back.", style="#86aeb2")))
        self._update_history_status()

    async def _refresh_conversations(self, *, manual: bool = False, connecting: bool = False) -> bool:
        if self._shutting_down or self._modal_depth:
            return False
        self._conversation_generation += 1
        generation = self._conversation_generation
        self._refreshing = True
        if connecting or manual:
            self._set_status(
                "Connecting..." if connecting else "Refreshing conversations...",
                tone="busy", priority=0, force=manual,
            )
        conversations: list[Conversation] | None = None
        error: Exception | None = None
        try:
            async with self._backend_lock:
                if (
                    self._shutting_down
                    or self._modal_depth
                    or generation != self._conversation_generation
                ):
                    return False
                await self._ensure_started_locked()
                conversations = await self.backend.conversations()
        except Exception as exc:
            error = exc
        finally:
            if generation == self._conversation_generation:
                self._refreshing = False

        if (
            self._shutting_down
            or self._modal_depth
            or generation != self._conversation_generation
        ):
            return False
        if error is not None:
            self._last_refresh_failed = True
            self._set_status(
                f"Refresh failed: {self._exception_text(error)}. Press Ctrl+r to retry.",
                tone="error", priority=2, force=manual,
            )
            return False

        updated = list(conversations or [])
        changed = updated != self._conversations
        recovered = self._last_refresh_failed
        self._last_refresh_failed = False
        if not changed and not manual and not recovered:
            return True
        if changed:
            self._last_activity_at = time.monotonic()
            self._idle_poll_skip = 0
        was_encrypted = self._view_once_chat_encrypted()
        self._conversations = updated
        self._save_draft()
        if changed:
            await self._rebuild_inbox()
            self._set_chat_chrome()
        if self._view_once_chat_encrypted() != was_encrypted:
            # The staged chips offer the view-once label only in an
            # encrypted chat, so the strip follows the flag.
            self._sync_staging_strip(preserve_pin=False)
        # A refresh that works again clears its own earlier error, nothing else.
        if not recovered:
            recovered = str(self.query_one("#status", Static).content).startswith("Refresh failed")
        focused = self.focused
        focused_id = focused.id if focused is not None else None
        if self._selected_id is not None and focused_id == "composer":
            enter_hint = (
                "Enter sends reply" if self._reply_target is not None else "Enter sends"
            )
            status_text = f"{len(self._conversations)} conversations. {enter_hint}; Esc goes back."
        elif self._selected_id is not None and isinstance(focused, ConversationView):
            enter_hint = (
                "Enter focuses the composer"
                if self._message_cursor_id is not None
                else "Up selects a message"
            )
            status_text = f"{len(self._conversations)} conversations. {enter_hint}."
        else:
            status_text = (
                f"{len(self._conversations)} conversations. "
                "Enter opens a chat; / searches."
            )
        self._set_status(
            status_text,
            tone="ok", priority=1 if manual else 0, force=recovered,
        )
        return True

    async def _load_messages(
        self,
        thread_id: str,
        *,
        generation: int | None = None,
        preserve_scroll: bool = False,
        refresh: bool = False,
    ) -> None:
        if self._shutting_down or self._modal_depth:
            return
        if generation is None:
            self._message_generation += 1
            generation = self._message_generation
        self._loading_messages = True
        messages: list[Message] | None = None
        error: Exception | None = None
        try:
            async with self._backend_lock:
                if (
                    self._shutting_down
                    or self._modal_depth
                    or generation != self._message_generation
                ):
                    return
                if thread_id != self._selected_id:
                    return
                await self._ensure_started_locked()
                if refresh and getattr(self.backend, "supports_refresh", False):
                    messages = await self.backend.messages(thread_id, refresh=True)
                else:
                    messages = await self.backend.messages(thread_id)
        except Exception as exc:
            error = exc
        finally:
            if generation == self._message_generation:
                self._loading_messages = False

        if (
            self._shutting_down
            or self._modal_depth
            or generation != self._message_generation
            or thread_id != self._selected_id
        ):
            return
        if error is not None:
            self._render_load_error(thread_id, error)
            self._set_status(
                f"Could not load messages: {self._exception_text(error)}. Press Ctrl+r to retry.",
                tone="error", priority=2,
            )
            return
        new_messages = list(messages or [])
        player = self._inline_player
        if player is not None and player.thread_id == thread_id:
            attachment_id = str(player.message_widget.widget_key[1])
            current = next(
                (
                    m
                    for m in new_messages
                    if str(m.id) == player.message_id
                    and str(m.attachment_id) == attachment_id
                ),
                None,
            )
            kind = (current.attachment_kind or "file") if current is not None else "file"
            detected = self._media_detected.get(player.cache_key, kind)
            kind_changed = kind not in {"video", "gif"} and not (
                player.loop and kind == "image" and detected == "gif"
            )
            if (
                current is None
                or current.unsent
                or not current.attachment_id
                or kind_changed
                or media_cache_key(thread_id, str(current.attachment_id))
                != player.cache_key
            ):
                self._stop_inline()
        audio = self._audio_player
        if audio is not None and audio.thread_id == thread_id:
            attachment_id = str(audio.widget_key[1])
            current = next(
                (
                    m
                    for m in new_messages
                    if str(m.id) == audio.message_id
                    and str(m.attachment_id) == attachment_id
                ),
                None,
            )
            if (
                current is None
                or current.unsent
                or not current.attachment_id
                or (current.attachment_kind or "") != "audio"
                or media_cache_key(thread_id, str(current.attachment_id))
                != audio.cache_key
            ):
                self._stop_audio(restore=False)
        cursor_id = (
            self._message_cursor_id
            if self._message_cursor_thread_id == thread_id
            else None
        )
        selection_stable = (
            cursor_id == self._rendered_cursor_id
            and not (self._message_cursor_thread_id is not None and cursor_id is None)
            and (
                cursor_id is None
                or any(message.id == cursor_id for message in new_messages)
            )
        )
        if (
            self._rendered_thread_id == thread_id
            and new_messages == self._current_messages
            and selection_stable
        ):
            if thread_id in self._history_hold:
                self.call_after_refresh(self._apply_history_hold, thread_id)
            if self._media_retry_pending:
                self._retry_pending_media_after_refresh(thread_id, new_messages)
            return
        self._last_activity_at = time.monotonic()
        self._idle_poll_skip = 0
        # Index once per changed snapshot instead of scanning per attachment.
        by_part = {(m.id, m.attachment_id): m for m in new_messages}
        for old in self._current_messages:
            if not old.attachment_id or not old.id:
                continue
            match = by_part.get((old.id, old.attachment_id)) or by_part.get((old.id, ""))
            if match is None:
                # Message dropped out of the loaded window entirely — do NOT
                # delete the cache; it may still exist on the backend.
                continue
            # Message is still present. Delete cache only if it was unsent
            # or its attachment was removed.
            if match.unsent or (old.attachment_id and not match.attachment_id):
                self._invalidate_media_for_unsent(thread_id, old)
        self._validate_reply_target(thread_id, new_messages)
        if preserve_scroll:
            self._note_new_messages(thread_id, new_messages)
        self._render_messages(thread_id, new_messages, preserve_scroll=preserve_scroll)
        self._sync_new_messages_button()
        self._retry_pending_media_after_refresh(thread_id, new_messages)
        self._set_status(
            f"{len(new_messages)} messages. Enter sends; Esc goes back.",
            tone="ok", priority=0 if preserve_scroll else 1,
        )

    # -- older-message history ---------------------------------------------

    # Minimum pause (seconds) since the last user input before a retry
    # after a failed history request is allowed.
    HISTORY_KEY_THROTTLE = 0.4

    def _update_history_status(self) -> None:
        """Refresh the status row above the message list."""
        if not self._ui_ready:
            return
        status = self.query_one("#history-status", Static)
        thread_id = self._selected_id
        force = bool(self._history_hold)
        if thread_id is None or self._rendered_thread_id != thread_id:
            self._update_static_text(status, Text(""), force=force)
            status.set_class(False, "-loading")
            status.set_class(False, "-error")
            return
        if thread_id in self._history_loading:
            self._update_static_text(
                status, Text("Loading older messages…", style="#5eead4"), force=force
            )
            status.set_class(True, "-loading")
            status.set_class(False, "-error")
            return
        status.set_class(False, "-loading")
        if thread_id in self._history_exhausted:
            self._update_static_text(
                status, Text("Start of conversation", style="#86aeb2"), force=force
            )
            status.set_class(False, "-error")
            return
        error = self._history_error.get(thread_id)
        if error is not None:
            self._update_static_text(
                status, Text(f"{error} — scroll up to retry", style="#fecdd3"),
                force=force,
            )
            status.set_class(True, "-error")
            return
        status.set_class(False, "-error")
        if not self._current_messages:
            self._update_static_text(
                status, Text("Scroll up to load messages", style="#86aeb2"), force=force
            )
        else:
            self._update_static_text(status, Text(""), force=force)

    def _can_load_history(self, thread_id: str) -> bool:
        """True when a history request may be started for this thread."""
        if self._shutting_down or self._modal_depth:
            return False
        if thread_id != self._selected_id:
            return False
        if self._rendered_thread_id != thread_id:
            return False
        if thread_id in self._history_loading:
            return False
        if thread_id in self._history_exhausted:
            return False
        return True

    def _trigger_history_load(self) -> None:
        """Entry point for every user-action trigger.

        Only one request per chat at a time; repeats while loading are
        ignored.  Records whether the request was made at the actual top
        (y <= 0) so a pin_required response can be deferred when the user
        is merely approaching the top.
        """
        thread_id = self._selected_id
        if thread_id is None:
            return
        if self._message_window.start > 0:
            self._schedule_window_extension(thread_id)
            return
        if not self._can_load_history(thread_id):
            return
        view = self._mounted_conversation()
        if view is None:
            return
        self._history_request_at_top = (
            self._message_window.start == 0 and view.scroll_offset.y <= 0
        )
        self._history_error.pop(thread_id, None)
        self._history_loading.add(thread_id)
        self._history_generation += 1
        generation = self._history_generation
        self._update_history_status()
        self.run_worker(
            self._load_older_messages(thread_id, generation),
            name="m-tui-history",
            exclusive=False,
            exit_on_error=False,
        )

    def _release_history_hold(self) -> None:
        """Drop the place-hold: the user scrolled, selected, or switched."""
        thread_id = self._selected_id
        if thread_id is not None:
            self._history_hold.pop(thread_id, None)

    def _mark_user_scroll_intent(self, *, check_selection: bool = True) -> None:
        """Mark that the user initiated a scroll (wheel/key/scrollbar).

        Sets both the gesture-tracking timestamp (for the 0.4 s retry gap)
        and the scroll-intent timestamp (for the ~1 s user-caused window).
        """
        now = time.monotonic()
        self._last_user_input_time = now
        self._user_scroll_intent_at = now
        view = self._mounted_conversation()
        if view is not None:
            view._clear_selection_after_scroll = check_selection
        self._cancel_window_trim()

    def _on_conversation_scroll(self, old_y: float = 0.0, new_y: float = 0.0) -> None:
        """Handle a scroll position change in the conversation view.

        Called from ConversationView.watch_scroll_y with the old and new
        scroll_y values.  When a history hold exists, moves the hold by the
        scroll delta instead of dropping it, so an insertion's layout can
        still be compensated.  Checks whether an upward user movement near
        the top should load older messages; only movement caused by a fresh
        user intent (wheel/key/scrollbar within ~1 s) counts.
        """
        # Any scroll movement (including animated scrolls) counts as
        # activity: idle-time GC collections must not interrupt it.
        gc_tune.note_input()
        self._schedule_media_cull()
        delta = new_y - old_y
        if delta == 0:
            return
        self._cancel_window_trim()
        # Move the history hold by the user's scroll delta rather than
        # dropping it.  Only for user-caused scrolls; programmatic
        # adjustments (_history_scroll_adjustment) don't move the hold.
        if not self._history_scroll_adjustment:
            self._move_history_hold(delta)
        # Only upward movement can trigger a history load.
        if delta >= 0:
            thread_id = self._selected_id
            view = self._mounted_conversation()
            if view is None:
                return
            if view.is_pinned or new_y >= view.max_scroll_y:
                self._clear_new_messages()
            if (
                delta > 0
                and thread_id is not None
                and (view.is_pinned or new_y >= view.max_scroll_y)
            ):
                self._schedule_window_trim(thread_id)
            return
        # History-hold adjustments are programmatic; never load from them.
        if self._history_scroll_adjustment:
            return
        # Only scrolls caused by a fresh user intent count.  This is a
        # positive signal: wheel, key, and scrollbar handlers mark intent;
        # programmatic scrolls (opening, clamping, photo resize) don't.
        if time.monotonic() - self._user_scroll_intent_at > 1.0:
            return
        self._maybe_load_history_near_top()

    def _move_history_hold(self, delta: float) -> None:
        """Move the history hold's row offset by a user scroll delta.

        When the user scrolls by ``delta`` (positive = down), the held
        widget's row within the viewport changes by ``-delta``.  Updating
        the offset keeps the hold tracking the user's new position so a
        pending insertion can still be compensated.
        """
        thread_id = self._selected_id
        if thread_id is None:
            return
        hold = self._history_hold.get(thread_id)
        if hold is None:
            return
        widget_key, row_offset = hold
        self._history_hold[thread_id] = (widget_key, row_offset - delta)

    def _cancel_window_trim(self) -> None:
        self._window_trim_token += 1
        if self._window_trim_timer is not None:
            self._window_trim_timer.stop()
            self._window_trim_timer = None

    def _schedule_window_trim(self, thread_id: str) -> None:
        """Arm one idle trim when the mounted suffix is oversized."""
        self._cancel_window_trim()
        if (
            self._shutting_down
            or self._selected_id != thread_id
            or self._rendered_thread_id != thread_id
            or self._message_window.end - self._message_window.start
            <= self.MESSAGE_WINDOW_TRIM_THRESHOLD
        ):
            return
        self._window_trim_token += 1
        token = self._window_trim_token
        self._window_trim_timer = self.set_timer(
            self.MESSAGE_WINDOW_IDLE_SECONDS,
            lambda: self._trim_message_window_if_idle(thread_id, token),
        )

    def _trim_message_window_if_idle(self, thread_id: str, token: int) -> None:
        """Trim at the true bottom without disturbing active reading or work."""
        if token != self._window_trim_token:
            return
        self._window_trim_timer = None
        if (
            self._shutting_down
            or self._modal_depth
            or self._selected_id != thread_id
            or self._rendered_thread_id != thread_id
            or self._selection_owns_scroll()
            or self._window_extension_pending
            or self._loading_messages
            or self._refreshing
            or self._auto_refresh_running
            or self._sending
            or self._transferring
            or bool(self._history_loading)
        ):
            return
        player = self._inline_player
        if player is not None and not player.stopped:
            return
        audio = self._audio_player
        if audio is not None and not audio.stopped:
            return
        if (
            time.monotonic() - max(
                self._last_user_input_time,
                self._user_scroll_intent_at,
            )
            < self.MESSAGE_WINDOW_IDLE_SECONDS
        ):
            return
        view = self._mounted_conversation()
        if view is None:
            return
        if not (view.is_pinned or view.scroll_offset.y >= view.max_scroll_y):
            return
        if (
            self._message_window.end - self._message_window.start
            <= self.MESSAGE_WINDOW_TRIM_THRESHOLD
        ):
            return
        # Anchoring keeps the newest row fixed while older rows disappear.
        view.anchor()
        self._render_messages(
            thread_id,
            self._current_messages,
            preserve_scroll=True,
            force=True,
            window_trim=True,
        )

    def _schedule_window_extension(
        self,
        thread_id: str,
        *,
        amount: int = MESSAGE_WINDOW_GROW,
        ensure: tuple[str, str, int] | None = None,
    ) -> bool:
        """Schedule one memory-only extension after the current input event."""
        if ensure is None and self._message_window.start <= 0:
            return False
        if self._window_extension_pending:
            return True
        self._window_extension_pending = True
        self._window_extension_token += 1
        token = self._window_extension_token
        self.call_after_refresh(
            self._extend_window_from_memory,
            thread_id,
            token,
            amount,
            ensure,
        )
        return True

    def _extend_window_from_memory(
        self,
        thread_id: str,
        token: int,
        amount: int,
        ensure: tuple[str, str, int] | None,
    ) -> None:
        """Mount older cached messages without a request or loading status."""
        if token != self._window_extension_token:
            return
        self._window_extension_pending = False
        if (
            self._shutting_down
            or self._modal_depth
            or self._selected_id != thread_id
            or self._rendered_thread_id != thread_id
        ):
            return
        if ensure is None and self._message_window.start <= 0:
            return
        if ensure is not None and ensure in self._message_widgets:
            return
        before = self._message_window.start
        self._capture_history_hold(thread_id)
        self._render_messages(
            thread_id,
            self._current_messages,
            preserve_scroll=True,
            force=True,
            window_grow=amount,
            window_ensure=ensure,
        )
        if self._message_window.start != before or ensure is not None:
            self.call_after_refresh(self._apply_history_hold, thread_id)

    def _maybe_load_history_near_top(self) -> None:
        """Shared near-top history load trigger for all user upward movement.

        Called from the wheel handler (via _on_conversation_scroll), key
        handlers, and scrollbar-driven scrolls.  Loads older messages when
        the view is within one viewport height of the top, subject to the
        gesture rules: one request at a time, no retry after a non-success
        result without a >0.4 s pause at the actual top, and deferred
        pin_required only opening the dialog at y <= 0.
        """
        thread_id = self._selected_id
        if (
            thread_id is None
            or self._shutting_down
            or self._modal_depth
            or self._rendered_thread_id != thread_id
        ):
            return
        view = self._mounted_conversation()
        if view is None:
            return
        scroll_y = view.scroll_offset.y
        viewport_height = (
            view.scrollable_content_region.height
            or view.content_region.height
            or view.size.height
            or 24
        )
        if viewport_height <= 0:
            return
        # Near top = within one viewport height of the mounted window's top.
        if scroll_y > viewport_height:
            return
        # Cached messages always come first.  The deferred extension runs after
        # the wheel/key/scrollbar event, so its hold captures the new position.
        if self._message_window.start > 0:
            self._schedule_window_extension(thread_id)
            return
        if not self._can_load_history(thread_id):
            return
        at_actual_top = self._message_window.start == 0 and scroll_y <= 0

        # A deferred pin_required opens the dialog at the actual top.
        # Reaching the top in the same spin is enough (no pause required);
        # this check comes before the gesture-failed gate so the deferred
        # dialog is not blocked by it.
        if self._history_pin_deferred:
            if not at_actual_top:
                return
            self._history_pin_deferred = False
            self._history_gesture_failed = False
            self._history_generation += 1
            generation = self._history_generation
            self.run_worker(
                self._show_pin_dialog(thread_id, generation),
                name="m-tui-history-pin",
                exclusive=False,
                exit_on_error=False,
            )
            return

        # After a non-success result, the same continuous gesture must not
        # retry: require a >0.4 s pause since the last input AND y <= 0.
        if self._history_gesture_failed:
            now = time.monotonic()
            if now - self._last_user_input_time <= self.HISTORY_KEY_THROTTLE:
                return
            if not at_actual_top:
                return
            # Retry is allowed now; clear the flag so a failure of this
            # request sets it again.
            self._history_gesture_failed = False

        self._trigger_history_load()

    def _on_history_layout_changed(self) -> None:
        """Called by ConversationView._size_updated after super().

        virtual_region reads from the compositor map, which is updated
        after the layout pass.  The apply is deferred via
        call_after_refresh so it reads current positions.
        """
        self._schedule_media_cull()
        thread_id = self._selected_id
        if thread_id is None or thread_id not in self._history_hold:
            return
        if self._rendered_thread_id != thread_id:
            return
        self.call_after_refresh(self._apply_history_hold, thread_id)

    def _on_history_virtual_size_changed(self, delta: int) -> None:
        """Called by ConversationView.watch_virtual_size during layout.

        Shift scroll_y by the virtual-height delta so content that grew
        above the viewport stays at the same screen row in the same paint
        cycle.  Also stops any running scroll animation and shifts its
        target by the same delta, so the animation does not drag the view
        to a stale absolute position after the insertion.  Only acts while
        a history hold is active; the deferred _apply_history_hold
        fine-tunes afterwards using exact positions.
        """
        thread_id = self._selected_id
        if thread_id is None or thread_id not in self._history_hold:
            return
        if self._rendered_thread_id != thread_id or self._modal_depth:
            return
        view = self._mounted_conversation()
        if view is None:
            return
        self._mark_history_paint_pending(thread_id)
        if view.is_pinned:
            return
        new_y = max(0, view.scroll_y + delta)
        if new_y != view.scroll_y:
            self._history_scroll_adjustment = True
            try:
                # Stop a running scroll animation: its absolute target is
                # stale after the insertion.  Shift BOTH scroll_y and
                # scroll_target_y by delta: wheel scrolling computes its
                # next position from scroll_target_y, so a stale target
                # would yank the view back on the next wheel event.
                view.app.animator.force_stop_animation(view, "scroll_y")
                view.scroll_target_y = max(0, view.scroll_target_y + delta)
                view.scroll_y = new_y
            finally:
                self._history_scroll_adjustment = False

    def _capture_history_hold(self, thread_id: str) -> None:
        """Capture the top-visible widget and its row, right before render.

        Called at render time (not at request start) so scrolling during
        loading is respected: whatever is at the top when the new messages
        are rendered is what stays at the top.
        """
        view = self._mounted_conversation()
        if view is None:
            return
        if view.is_pinned:
            self._history_hold.pop(thread_id, None)
            return
        scroll_y = view.scroll_offset.y
        best_key: tuple[str, str, int] | None = None
        best_y = 0
        best_offset = 0
        for key, widget in self._message_widgets.items():
            region = self._view_region(widget)
            if region.y + region.height <= scroll_y:
                continue
            if best_key is None or region.y < best_y:
                best_key = key
                best_y = region.y
                best_offset = region.y - scroll_y
        if best_key is not None:
            self._history_hold[thread_id] = (best_key, best_offset)
            self._mark_history_paint_pending(thread_id)
        else:
            self._history_hold.pop(thread_id, None)

    def _apply_history_hold(self, thread_id: str) -> None:
        """Scroll so the held widget returns to its captured screen row."""
        if self._shutting_down or self._modal_depth or len(self._screen_stack) > 1:
            return
        if self._rendered_thread_id != thread_id or thread_id != self._selected_id:
            return
        hold = self._history_hold.get(thread_id)
        if hold is None:
            return
        view = self._mounted_conversation()
        if view is None:
            return
        if view.is_pinned:
            self._history_hold.pop(thread_id, None)
            return
        widget_key, row_offset = hold
        widget = self._message_widgets.get(widget_key)
        if widget is None:
            entries = self._compute_widget_keys(self._current_messages)
            if not any(key == widget_key for _m, key, _a, _s in entries):
                # The message itself was deleted; there is no row to restore.
                self._history_hold.pop(thread_id, None)
                return
            self._render_messages(
                thread_id,
                self._current_messages,
                preserve_scroll=True,
                force=True,
                window_ensure=widget_key,
            )
            widget = self._message_widgets.get(widget_key)
            if widget is None:
                self._history_hold.pop(thread_id, None)
                return
        target_y = max(0, self._view_region(widget).y - row_offset)
        current_y = view.scroll_offset.y
        if current_y != target_y:
            self._history_scroll_adjustment = True
            try:
                view.scroll_to(
                    y=target_y, animate=False, immediate=True,
                    release_anchor=False, force=True,
                )
            finally:
                self._history_scroll_adjustment = False
            # The compositor map can lag a layout pass; keep re-applying
            # after each refresh while the scroll is still moving so the
            # hold converges once the map catches up.
            if view.scroll_offset.y != current_y:
                self.call_after_refresh(self._apply_history_hold, thread_id)

    async def _load_older_messages(self, thread_id: str, generation: int) -> None:
        """Worker: call load_history, then refresh messages if loaded."""
        try:
            result: HistoryResult | None = None
            error: Exception | None = None
            try:
                async with self._backend_lock:
                    if (
                        self._shutting_down
                        or generation != self._history_generation
                        or thread_id != self._selected_id
                    ):
                        return
                    await self._ensure_started_locked()
                    result = await self.backend.load_history(thread_id)
            except Exception as exc:
                error = exc

            if (
                self._shutting_down
                or generation != self._history_generation
                or thread_id != self._selected_id
            ):
                return

            if error is not None:
                self._history_error[thread_id] = "Could not load older messages"
                self._history_gesture_failed = True
                self._update_history_status()
                return

            assert result is not None
            await self._handle_history_result(thread_id, result, generation)
        finally:
            # Only clear the loading flag if this worker still owns it;
            # a newer request for the same chat may have started meanwhile.
            if generation == self._history_generation:
                self._history_loading.discard(thread_id)
                self._update_history_status()

    async def _handle_history_result(
        self, thread_id: str, result: HistoryResult, generation: int
    ) -> None:
        """Process a load_history response.

        Sets _history_gesture_failed for any result that is not a success
        with added > 0, so the same continuous gesture cannot retry.  A
        pin_required received while near-top (not at y <= 0) is deferred:
        the dialog opens only on a new user request at the actual top.
        """
        if result.status == "end":
            self._history_exhausted.add(thread_id)
            self._history_gesture_failed = True
            self._update_history_status()
            return
        if result.status == "unavailable":
            reason = result.reason or "Older messages are unavailable"
            self._history_error[thread_id] = reason
            self._history_gesture_failed = True
            self._update_history_status()
            return
        if result.status == "pin_required":
            if not self._history_request_at_top:
                # Near-top (y > 0): do not interrupt; remember and open
                # the dialog only on a new request at the actual top.
                self._history_pin_deferred = True
                self._history_gesture_failed = True
                self._update_history_status()
                return
            self._update_history_status()
            await self._show_pin_dialog(thread_id, generation)
            return
        if result.status == "restore_pending":
            await self._handle_restore_pending(thread_id, generation)
            return
        # status == "loaded"
        if result.added == 0:
            self._history_error[thread_id] = "No new messages yet"
            self._history_gesture_failed = True
            self._update_history_status()
            return
        # Success with added > 0: the same spin may load the next page.
        self._history_gesture_failed = False
        self._history_pin_deferred = False
        # Fetch the updated message list and re-render with place kept.
        await self._refresh_after_history(thread_id, generation)

    async def _refresh_after_history(self, thread_id: str, generation: int) -> None:
        """Re-fetch messages after history loaded and re-render in place."""
        messages: list[Message] | None = None
        error: Exception | None = None
        try:
            async with self._backend_lock:
                if (
                    self._shutting_down
                    or generation != self._history_generation
                    or thread_id != self._selected_id
                ):
                    return
                messages = await self.backend.messages(thread_id)
        except Exception as exc:
            error = exc

        if (
            self._shutting_down
            or generation != self._history_generation
            or thread_id != self._selected_id
        ):
            return
        if error is not None:
            self._history_error[thread_id] = "Could not refresh messages"
            self._history_gesture_failed = True
            self._update_history_status()
            return
        self._history_error.pop(thread_id, None)
        # Capture the hold NOW (at render time), so scrolling during the
        # load is respected, then render and apply the hold after layout.
        self._capture_history_hold(thread_id)
        new_messages = list(messages or [])
        self._render_messages(
            thread_id,
            new_messages,
            preserve_scroll=True,
            window_grow=len(new_messages),
        )
        self.call_after_refresh(self._apply_history_hold, thread_id)
        self._update_history_status()

    async def _show_pin_dialog(self, thread_id: str, generation: int) -> None:
        """Show the PIN dialog; on success continue the history request once."""
        if (
            self._shutting_down
            or self._modal_depth
            or thread_id != self._selected_id
        ):
            return

        async def on_submit(pin: str) -> RestoreResult:
            # The PIN exists only in this call frame; never log or store it.
            try:
                async with self._backend_lock:
                    if self._shutting_down:
                        return RestoreResult(
                            status="unavailable",
                            reason="The app is shutting down.",
                        )
                    await self._ensure_started_locked()
                    result = await self.backend.restore_history(pin)
                    return result
            except Exception:
                return RestoreResult(
                    status="unavailable",
                    reason="It is unknown whether the attempt counted; check Messenger before retrying.",
                )
            finally:
                pin = ""

        await self._push_modal(
            PinDialog(on_submit),
            thread_id,
            lambda success: self._pin_dialog_closed(thread_id, generation, success),
        )

    async def _pin_dialog_closed(
        self, thread_id: str, generation: int, result: str | None
    ) -> None:
        """After the PIN dialog closes, continue history once on success."""
        if result != "success":
            # Cancelled or failed: the same gesture must not retry.
            self._history_gesture_failed = True
            self._update_history_status()
            return
        if (
            self._shutting_down
            or generation != self._history_generation
            or thread_id != self._selected_id
        ):
            return
        # Restore succeeded: continue the original history request once.
        self._history_loading.add(thread_id)
        self._history_generation += 1
        generation = self._history_generation
        self._update_history_status()
        self.run_worker(
            self._load_older_messages(thread_id, generation),
            name="m-tui-history",
            exclusive=False,
            exit_on_error=False,
        )

    async def _handle_restore_pending(self, thread_id: str, generation: int) -> None:
        """history returned restore_pending: call restore without a PIN once."""
        self._history_loading.add(thread_id)
        self._update_history_status()
        status = self.query_one("#history-status", Static)
        self._update_static_text(
            status, Text("Finishing setup…", style="#5eead4")
        )
        try:
            result: RestoreResult | None = None
            error: Exception | None = None
            try:
                async with self._backend_lock:
                    if (
                        self._shutting_down
                        or generation != self._history_generation
                        or thread_id != self._selected_id
                    ):
                        return
                    await self._ensure_started_locked()
                    result = await self.backend.restore_history()
            except Exception as exc:
                error = exc

            if (
                self._shutting_down
                or generation != self._history_generation
                or thread_id != self._selected_id
            ):
                return

            if error is not None:
                self._history_error[thread_id] = "Setup could not be finished"
                self._history_gesture_failed = True
                self._update_history_status()
                return

            assert result is not None
            if result.status in {"done", "already_done"}:
                # Continue the history request once.
                self._history_generation += 1
                new_generation = self._history_generation
                self.run_worker(
                    self._load_older_messages(thread_id, new_generation),
                    name="m-tui-history",
                    exclusive=False,
                    exit_on_error=False,
                )
                return
            reason = result.reason or "Setup could not be finished"
            self._history_error[thread_id] = reason
            self._history_gesture_failed = True
            self._update_history_status()
        finally:
            if generation == self._history_generation:
                self._history_loading.discard(thread_id)
                self._update_history_status()

    async def _open_conversation(self, thread_id: str) -> None:
        if self._shutting_down:
            return
        if isinstance(self.screen, MediaViewer):
            self.screen.action_force_close()
            try:
                async with asyncio.timeout(1.0):
                    while self._modal_depth:
                        await asyncio.sleep(0)
            except TimeoutError:
                return
        composer = self.query_one("#composer", Input)
        self.screen.set_class(False, "searching")
        if self._selected_id == thread_id:
            if self._message_cursor_id is not None:
                self._exit_message_selection()
            elif not self._sending and not self._transferring and not self._modal_depth:
                composer.focus()
            return

        self._stop_inline()
        self._stop_audio(restore=False)
        self._save_draft()
        self._clear_message_selection()
        self._modal_generation += 1
        previous_id = self._selected_id
        self._reset_media_culling(previous_id)
        self._prune_sixel_cache()
        # The closed chat's widgets and photos must become collectable:
        # unfreeze the GC heap, mark it dirty for the next idle collect,
        # and return freed memory to the OS.
        gc_tune.on_chat_switch()
        self._gc_mark_dirty()
        self._schedule_malloc_trim()
        self._selected_id = str(thread_id)
        self._clipboard_generation += 1
        self._sync_staging_strip(preserve_pin=False)
        for item in self._staging.items(self._selected_id):
            self._schedule_staged_thumbnail(self._selected_id, item)
        self._highlighted_id = str(thread_id)
        self._message_generation += 1
        generation = self._message_generation
        self._media_queue.clear()
        self._media_queue_thread = None
        # Reset per-chat history state; invalidate any in-flight request for
        # the previous chat so its late response cannot touch the new chat.
        self._history_generation += 1
        if previous_id is not None:
            self._history_loading.discard(previous_id)
            self._history_hold.pop(previous_id, None)
        self._history_hold.pop(thread_id, None)
        # Reset infinite-scroll gesture state for the new chat.
        self._history_gesture_failed = False
        self._history_pin_deferred = False
        self._history_request_at_top = True
        self._set_chat_chrome()
        draft = self._drafts.get(self._selected_id, "")
        self._set_composer_value(draft)
        # The composer is single-line; the cursor is part of the draft.
        cursor = self._draft_cursors.get(self._selected_id)
        composer.cursor_position = len(draft) if cursor is None else min(cursor, len(draft))
        self._restore_reply_draft()
        self._render_loading()
        self._set_status(
            f"Opening {self._title_for(self._selected_id)}...",
            tone="busy", priority=1, force=True,
        )
        if self._sending or self._transferring:
            self._focus_composer_when_idle = True
        elif not self._modal_depth:
            composer.focus()
        await self._load_messages(self._selected_id, generation=generation)
        if self._selected_id == thread_id:
            self._validate_reply_target(thread_id, self._current_messages)

    async def _send_submission(self, thread_id: str | None) -> None:
        """Run one composer submission without blocking the message pump."""
        generation = self._send_generation
        try:
            await self._send_current(_guard_already_set=True)
        finally:
            if generation == self._send_generation:
                self._sending = False
                if self._ui_ready and not self._shutting_down:
                    self._set_chat_chrome()
                    if not self._modal_depth and (
                        self._focus_composer_when_idle and self._selected_id is not None
                        or self._selected_id == thread_id
                    ):
                        self.query_one("#composer", Input).focus()
                    self._focus_composer_when_idle = False
            self._send_submission_finished_at = time.monotonic()
            # Keys and submits already queued ahead of this callback are old.
            self.call_later(self._release_send_submission)

    def _release_send_submission(self) -> None:
        self._send_submission_active = False

    def _handle_composer_enter_key(self, event: events.Key) -> bool:
        """Drop active sends and key events queued before the last finish."""
        if not (
            self._send_submission_active
            or self._sending
            or self._transferring
            or event.time < self._send_submission_finished_at
        ):
            return False
        event.stop()
        event.prevent_default()
        return True

    async def _send_current(self, *, _guard_already_set: bool = False) -> None:
        if self._shutting_down or self._modal_depth:
            return
        if self._transferring:
            self._set_status(
                "A transfer is already in progress; your draft is safe.",
                tone="busy", priority=1, force=True,
            )
            return
        if (self._sending or self._send_submission_active) and not _guard_already_set:
            self._set_status(
                "A send is already in progress; your draft is safe.",
                tone="busy", priority=1, force=True,
            )
            return
        thread_id = self._selected_id
        composer = self.query_one("#composer", Input)
        if thread_id is None:
            self._set_status(
                "Open a conversation before sending.",
                tone="error", priority=2, force=True,
            )
            return
        if self._staging.has_items(thread_id):
            await self._send_staged_and_text(thread_id)
            return
        text = composer.value
        if not text.strip():
            self._set_status(
                "Type a message before pressing Enter.",
                tone="busy", priority=1, force=True,
            )
            return

        reply_target = self._reply_target
        if reply_target is not None and reply_target[0] != thread_id:
            self._clear_reply_target()
            reply_target = None
        self._save_draft()
        self._send_generation += 1
        send_generation = self._send_generation
        self._sending = True
        composer.disabled = True
        self._set_status(
            "Sending reply... composer locked to prevent duplicate sends."
            if reply_target is not None
            else "Sending... composer locked to prevent duplicate sends.",
            tone="busy", priority=1, force=True,
        )
        error: Exception | None = None
        try:
            try:
                async with self._backend_lock:
                    if self._shutting_down:
                        return
                    await self._ensure_started_locked()
                    if reply_target is None:
                        await self.backend.send(thread_id, text)
                    else:
                        await self.backend.reply(thread_id, reply_target[1], text)
            except Exception as exc:
                error = exc

            if self._shutting_down:
                return
            if error is not None:
                if self._drafts.get(thread_id) in (None, "", text):
                    self._drafts[thread_id] = text
                if self._selected_id == thread_id and not composer.value:
                    self._set_composer_value(text)
                if is_unconfirmed_send_error(error):
                    action = "Reply" if reply_target is not None else "Message"
                    self._set_status(
                        f"{action} delivery is unconfirmed: {self._exception_text(error)}. "
                        "Check the chat before pressing Enter again; draft kept.",
                        tone="error", priority=2, force=True,
                    )
                else:
                    action = "Reply" if reply_target is not None else "Send"
                    self._set_status(
                        f"{action} failed: {self._exception_text(error)}. Draft kept; press Enter to retry.",
                        tone="error", priority=2, force=True,
                    )
                return

            if reply_target is not None and self._reply_target == reply_target:
                self._clear_reply_target()
            if self._drafts.get(thread_id) == text:
                self._drafts.pop(thread_id, None)
            if self._selected_id == thread_id and composer.value == text:
                self._set_composer_value("")
                self._drafts.pop(thread_id, None)
            await self._refresh_conversations()
            if self._selected_id == thread_id and not self._shutting_down:
                await self._load_messages(thread_id)
            self._set_status(
                "Reply sent." if reply_target is not None else "Message sent.",
                tone="ok", priority=2, force=True,
            )
        finally:
            if send_generation == self._send_generation:
                self._sending = False
                if self._ui_ready and not self._shutting_down:
                    composer.disabled = self._transferring or self._selected_id is None
                    if not self._modal_depth and (
                        self._focus_composer_when_idle and self._selected_id is not None
                        or self._selected_id == thread_id
                    ):
                        composer.focus()
                    self._focus_composer_when_idle = False

    async def _send_staged_and_text(self, thread_id: str) -> None:
        if any(item.view_once for item in self._staging.items(thread_id)):
            conversation = self._conversation_for(thread_id)
            if conversation is None or not conversation.encrypted:
                self._set_status(
                    "View once works only in encrypted chats. Nothing was sent; "
                    "everything stays staged.",
                    tone="error", priority=2, force=True,
                )
                return
        composer = self.query_one("#composer", Input)
        text = composer.value
        has_text = bool(text.strip())
        reply_target = self._reply_target
        if reply_target is not None and reply_target[0] != thread_id:
            self._clear_reply_target()
            reply_target = None
        self._save_draft()
        self._send_generation += 1
        send_gen = self._send_generation
        self._transfer_generation += 1
        transfer_gen = self._transfer_generation
        self._sending = True
        self._transferring = True
        self._set_chat_chrome()
        sent_attachments = 0
        sent_view_once = 0
        try:
            while self._staging.has_items(thread_id):
                if self._shutting_down or self._selected_id != thread_id:
                    return
                item = self._staging.items(thread_id)[0]
                if item.view_once:
                    kind = "video" if item.view_once_kind == "video" else "photo"
                    self._set_status(
                        f"Sending view-once {kind}... composer locked to prevent duplicate sends.",
                        tone="busy", priority=1, force=True,
                    )
                else:
                    self._set_status(
                        f"Sending {item.display_name}... composer locked to prevent duplicate sends.",
                        tone="busy", priority=1, force=True,
                    )
                try:
                    async with self._backend_lock:
                        if self._shutting_down or self._selected_id != thread_id:
                            return
                        await self._ensure_started_locked()
                        if item.view_once:
                            await self.backend.send_attachment(
                                thread_id,
                                str(item.path),
                                image=item.view_once_kind == "photo",
                                view_once=item.view_once,
                            )
                        else:
                            await self.backend.send_attachment(
                                thread_id, str(item.path), image=item.send_as_image
                            )
                except Exception as exc:
                    if self._shutting_down:
                        return
                    unconfirmed = is_unconfirmed_send_error(exc)
                    if unconfirmed:
                        self._staging.pop_first(thread_id)
                        if self._selected_id == thread_id:
                            self._sync_staging_strip(preserve_pin=False)
                        status_msg = (
                            f"Delivery of {item.display_name} is unconfirmed: "
                            f"{self._exception_text(exc)}. Removed from staging to avoid "
                            f"duplicate send; check the conversation before retrying. "
                            f"Remaining items and draft kept."
                        )
                    else:
                        status_msg = (
                            f"Send failed for {item.display_name}: "
                            f"{self._exception_text(exc)}. Remaining items and draft kept; "
                            f"no automatic retry was attempted."
                        )
                    if sent_attachments > 0:
                        try:
                            await self._refresh_conversations()
                            if self._selected_id == thread_id and not self._shutting_down:
                                await self._load_messages(thread_id)
                        except Exception:
                            pass
                    self._set_status(status_msg, tone="error", priority=2, force=True)
                    return
                self._staging.pop_first(thread_id)
                sent_attachments += 1
                if item.view_once:
                    sent_view_once += 1
                if self._selected_id == thread_id:
                    self._sync_staging_strip(preserve_pin=False)
            if has_text:
                if self._shutting_down or self._selected_id != thread_id:
                    return
                self._set_status(
                    "Sending reply..." if reply_target is not None else "Sending message...",
                    tone="busy", priority=1, force=True,
                )
                try:
                    async with self._backend_lock:
                        if self._shutting_down or self._selected_id != thread_id:
                            return
                        await self._ensure_started_locked()
                        if reply_target is None:
                            await self.backend.send(thread_id, text)
                        else:
                            await self.backend.reply(thread_id, reply_target[1], text)
                except Exception as exc:
                    if self._shutting_down:
                        return
                    if self._drafts.get(thread_id) in (None, "", text):
                        self._drafts[thread_id] = text
                    if self._selected_id == thread_id and not composer.value:
                        self._set_composer_value(text)
                    try:
                        await self._refresh_conversations()
                        if self._selected_id == thread_id and not self._shutting_down:
                            await self._load_messages(thread_id)
                    except Exception:
                        pass
                    action = "Reply" if reply_target is not None else "Message"
                    if is_unconfirmed_send_error(exc):
                        self._set_status(
                            f"{action} delivery is unconfirmed: {self._exception_text(exc)}. "
                            f"Check the conversation before retrying; draft kept.",
                            tone="error", priority=2, force=True,
                        )
                    else:
                        self._set_status(
                            f"{action} failed: {self._exception_text(exc)}. "
                            f"Draft kept; press Enter to retry.",
                            tone="error", priority=2, force=True,
                        )
                    return
                if reply_target is not None and self._reply_target == reply_target:
                    self._clear_reply_target()
                if self._drafts.get(thread_id) == text:
                    self._drafts.pop(thread_id, None)
                if self._selected_id == thread_id and composer.value == text:
                    self._set_composer_value("")
                    self._drafts.pop(thread_id, None)
            if not self._shutting_down and self._selected_id == thread_id:
                try:
                    await self._refresh_conversations()
                    await self._load_messages(thread_id)
                except Exception:
                    pass
                if has_text and meta_ai.has_question(text):
                    self._schedule_meta_ai_follow_up(thread_id)
            if has_text and reply_target is not None:
                ok_msg = "Attachments and reply sent."
            elif has_text:
                ok_msg = "Attachments and message sent."
            elif reply_target is not None:
                # Attachments never carry the reply; say so, because the
                # armed target stays visible for the text that follows.
                if sent_attachments == 1:
                    ok_msg = "Attachment sent; the reply still waits for text."
                else:
                    ok_msg = (
                        f"{sent_attachments} attachments sent; the reply still "
                        "waits for text."
                    )
            elif sent_attachments == 1:
                ok_msg = "Attachment sent."
            else:
                ok_msg = f"{sent_attachments} attachments sent."
            if sent_view_once:
                if sent_view_once == sent_attachments and not has_text:
                    ok_msg = (
                        "View-once attachment sent."
                        if sent_attachments == 1
                        else f"{sent_attachments} view-once attachments sent."
                    )
                else:
                    ok_msg = (
                        ok_msg.removesuffix(".") + f" ({sent_view_once} view-once)."
                    )
            self._set_status(ok_msg, tone="ok", priority=2, force=True)
        finally:
            if send_gen == self._send_generation:
                self._sending = False
            if transfer_gen == self._transfer_generation:
                self._transferring = False
            if self._ui_ready and not self._shutting_down:
                self._set_chat_chrome()
                if self._selected_id == thread_id:
                    self._sync_staging_strip(preserve_pin=False)
                if not self._modal_depth and (
                    (self._focus_composer_when_idle and self._selected_id is not None)
                    or self._selected_id == thread_id
                ):
                    composer.focus()
                self._focus_composer_when_idle = False

    async def _refresh_all(self, *, manual: bool = False) -> None:
        refreshed = await self._refresh_conversations(manual=manual)
        if not refreshed or self._shutting_down or self._modal_depth:
            return
        thread_id = self._selected_id
        if thread_id is not None:
            await self._load_messages(
                thread_id, preserve_scroll=not manual, refresh=manual
            )
        self._show_pending_notices()

    def _show_pending_notices(self) -> None:
        """Show what the helper reported after an earlier request was answered.

        A message that was sent is delivered even when its follow-up failed, so
        the helper reports that failure as a notice instead of an error.
        """
        if self._shutting_down:
            return
        take_notices = getattr(self.backend, "take_notices", None)
        if take_notices is None:
            return
        for notice in take_notices():
            self._set_status(notice, tone="error", priority=2, force=True)

    def _refresh_tick(self) -> None:
        now = time.monotonic()
        if (
            self._shutting_down
            or self._auto_refresh_running
            or self._first_refresh_running
            or self._modal_depth
            or self._sending
            or self._transferring
            or (now - self._user_scroll_intent_at < 0.8)
        ):
            return
        # Adaptive idle backoff when untouched in background: 3s active, 6s after
        # 60s idle, 12s after 5m idle. Resets immediately on any input or change.
        idle = now - self._last_activity_at
        if idle > 300.0:
            self._idle_poll_skip = (self._idle_poll_skip + 1) % 4
            if self._idle_poll_skip != 0:
                return
        elif idle > 60.0:
            self._idle_poll_skip = (self._idle_poll_skip + 1) % 2
            if self._idle_poll_skip != 0:
                return
        self._auto_refresh_running = True
        self.run_worker(
            self._run_auto_refresh(),
            name="m-tui-auto-refresh", exclusive=False, exit_on_error=False,
        )

    async def _run_auto_refresh(self) -> None:
        try:
            await self._refresh_all()
        finally:
            self._auto_refresh_running = False

    def _schedule_meta_ai_follow_up(self, thread_id: str) -> None:
        """Poll promptly after sending a @Meta AI prompt so replies appear live."""
        if self._shutting_down or self.is_headless:
            return
        self._last_activity_at = time.monotonic()
        self._idle_poll_skip = 0
        for delay in (2.8, 5.6, 9.5):
            self.set_timer(
                delay,
                lambda tid=thread_id: self._meta_ai_follow_up_tick(tid),
            )

    def _meta_ai_follow_up_tick(self, thread_id: str) -> None:
        if (
            self._shutting_down
            or self._auto_refresh_running
            or self._modal_depth
            or self._sending
            or self._transferring
            or self._selected_id != thread_id
        ):
            return
        self._last_activity_at = time.monotonic()
        self._idle_poll_skip = 0
        self._auto_refresh_running = True
        self.run_worker(
            self._run_auto_refresh(),
            name="m-tui-meta-ai-refresh",
            exclusive=False,
            exit_on_error=False,
        )

    def _action_thread(self, action: str) -> str | None:
        if self._shutting_down or self._modal_depth:
            return None
        thread_id = self._selected_id
        if thread_id is None:
            self._set_status(
                f"Open a conversation before using {action}.",
                tone="error", priority=2, force=True,
            )
            return None
        if self._sending or self._transferring:
            self._set_status(
                "A send or transfer is already in progress; your draft is safe.",
                tone="busy", priority=1, force=True,
            )
            return None
        return thread_id

    def _restore_composer_focus(self, thread_id: str) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._sending
            or self._transferring
            or self._selected_id != thread_id
            or self._mounted_conversation() is None
        ):
            return
        self.query_one("#composer", Input).focus()

    async def _push_modal(
        self,
        screen: ModalScreen,
        thread_id: str,
        callback: Callable[[object], Awaitable[None]],
    ) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._selected_id != thread_id
        ):
            return
        self._save_draft()
        player = self._inline_player
        self._inline_resume_after_modal = player is not None and not player.paused
        if player is not None:
            player.pause()
        self._modal_generation += 1
        generation = self._modal_generation
        self._modal_depth += 1

        async def closed(result: object) -> None:
            self._modal_depth = max(0, self._modal_depth - 1)
            if self._shutting_down:
                return
            if generation == self._modal_generation and self._selected_id == thread_id:
                await callback(result)
            if (
                not self._shutting_down
                and not self._modal_depth
                and not self._loading_messages
                and self._selected_id is not None
                and self._rendered_thread_id != self._selected_id
            ):
                await self._load_messages(self._selected_id, preserve_scroll=True)
            if (
                not self._shutting_down
                and not self._modal_depth
                and self._selected_id is not None
                and self.focused is None
                and self._mounted_conversation() is not None
            ):
                if self._message_cursor_id is not None:
                    self.query_one("#conversation", ConversationView).focus()
                else:
                    self.query_one("#composer", Input).focus()
            pending_resize = self._inline_pending_resize
            self._inline_pending_resize = None
            if (
                not self._shutting_down
                and not self._modal_depth
                and pending_resize is not None
            ):
                self._inline_resume_after_modal = False
                self._restart_inline_after_resize(*pending_resize)
            elif (
                not self._shutting_down
                and not self._modal_depth
                and self._inline_resume_after_modal
            ):
                player = self._inline_player
                if player is not None and player.thread_id == thread_id:
                    player.resume()
            self._inline_resume_after_modal = False
            # Resume a paused media queue when the modal closes.
            self._resume_media_queue()
            self._schedule_media_cull()

        await self.push_screen(screen, closed)

    async def action_emoji(self) -> None:
        thread_id = self._action_thread("F2 emoji")
        if thread_id is None:
            return
        composer = self.query_one("#composer", Input)
        cursor_position = composer.cursor_position
        await self._push_modal(
            EmojiPicker(), thread_id,
            lambda result: self._emoji_closed(thread_id, cursor_position, result),
        )

    async def _emoji_closed(
        self, thread_id: str, cursor_position: int, result: str | None,
    ) -> None:
        composer = self.query_one("#composer", Input)
        if result is None:
            self._set_status("Emoji cancelled; draft kept.", tone="info", priority=2, force=True)
        else:
            composer.cursor_position = min(cursor_position, len(composer.value))
            composer.insert_text_at_cursor(result)
            self._save_draft()
            self._set_status(
                "Emoji inserted at the cursor; draft preserved.",
                tone="ok", priority=2, force=True,
            )
        self.call_after_refresh(self._restore_composer_focus, thread_id)

    async def _begin_reply(self) -> None:
        captured = self._action_message("reply")
        if captured is None:
            return
        thread_id, message_id, message = captured
        preview = message.text
        if not preview or _is_generated_caption(preview, message.attachment_kind or "file"):
            if message.attachment_id:
                preview = _kind_label(message.attachment_kind or "file")
            else:
                preview = "Unavailable message"
        self._save_draft()
        self._reply_target = (
            thread_id, message_id,
            ReplyTo(sender=str(message.sender), text=preview[:120], id=message_id),
        )
        self._clear_message_selection()
        self._refresh_message_render()
        self._update_reply_bar()
        self.query_one("#composer", Input).focus()
        self._set_status(
            "Reply target captured. Enter sends the reply; Esc cancels it and keeps the draft.",
            priority=1, force=True,
        )

    async def _begin_reaction(self) -> None:
        captured = self._action_message("reaction")
        if captured is None:
            return
        thread_id, message_id, message = captured
        can_remove = any(reaction.mine for reaction in message.reactions)
        await self._push_modal(
            EmojiPicker(allow_remove=can_remove), thread_id,
            lambda result: self._reaction_closed(thread_id, message_id, result),
        )

    async def _reaction_closed(
        self, thread_id: str, message_id: str, result: str | None,
    ) -> None:
        if result is None:
            self._set_status("Reaction cancelled; draft preserved.", priority=2, force=True)
            self.call_after_refresh(self._restore_action_focus, thread_id, message_id)
            return
        await self._perform_message_action(thread_id, message_id, "react", result)

    async def _begin_unsend(self) -> None:
        captured = self._action_message("unsend")
        if captured is None:
            return
        thread_id, message_id, message = captured
        if not message.from_me and message.sender != "You":
            self._set_status(
                "Only your own messages can be unsent.",
                tone="error", priority=2, force=True,
            )
            return
        await self._push_modal(
            ConfirmUnsendDialog(message), thread_id,
            lambda result: self._unsend_closed(thread_id, message_id, result),
        )

    async def _unsend_closed(
        self, thread_id: str, message_id: str, result: str | None,
    ) -> None:
        if result != "unsend":
            self._set_status(
                "Unsend cancelled; message and draft preserved.",
                priority=2, force=True,
            )
            self.call_after_refresh(self._restore_action_focus, thread_id, message_id)
            return
        await self._perform_message_action(thread_id, message_id, "unsend")

    async def _perform_message_action(
        self, thread_id: str, message_id: str, operation: str, emoji: str = "",
    ) -> None:
        if operation not in {"react", "unsend"}:
            raise ValueError(f"unknown message action: {operation}")
        if (
            self._shutting_down
            or self._modal_depth
            or self._selected_id != thread_id
            or self._sending
            or self._transferring
        ):
            return
        label = "Reaction" if operation == "react" else "Unsend"
        self._send_generation += 1
        generation = self._send_generation
        self._sending = True
        self._set_chat_chrome()
        self._set_status(
            f"{label} in progress... composer locked to prevent duplicate actions.",
            tone="busy", priority=1, force=True,
        )
        error: Exception | None = None
        try:
            try:
                async with self._backend_lock:
                    if self._shutting_down:
                        return
                    await self._ensure_started_locked()
                    if operation == "react":
                        await self.backend.react(thread_id, message_id, emoji)
                    else:
                        await self.backend.unsend(thread_id, message_id)
            except Exception as exc:
                error = exc

            if self._shutting_down:
                return
            if error is not None:
                self._set_status(
                    f"{label} failed: {self._exception_text(error)}. "
                    "Draft kept; no automatic retry was attempted.",
                    tone="error", priority=2, force=True,
                )
                return

            await self._refresh_conversations()
            if self._selected_id == thread_id and not self._shutting_down:
                await self._load_messages(thread_id, preserve_scroll=True)
            self._set_status(
                "Reaction updated." if operation == "react" else "Message unsent.",
                tone="ok", priority=2, force=True,
            )
        finally:
            if generation == self._send_generation:
                self._sending = False
                if self._ui_ready and not self._shutting_down:
                    self._set_chat_chrome()
                    self.call_after_refresh(self._restore_action_focus, thread_id, message_id)

    async def action_send_image(self) -> None:
        await self._open_upload("image")

    async def action_send_file(self) -> None:
        await self._open_upload("file")

    async def action_image(self) -> None:
        await self.action_send_image()

    async def action_file(self) -> None:
        await self.action_send_file()

    async def _open_upload(self, kind: str) -> None:
        label = "image" if kind == "image" else "file"
        thread_id = self._action_thread(f"F{3 if kind == 'image' else 4} {label}")
        if thread_id is None:
            return
        await self._push_modal(
            TransferDialog(kind, self._title_for(thread_id)), thread_id,
            lambda path: self._upload_closed(thread_id, kind, path),
        )

    async def _upload_closed(self, thread_id: str, kind: str, path: str | None) -> None:
        label = "Image" if kind == "image" else "File"
        if path is None:
            self._set_status(f"{label} send cancelled; draft kept.", priority=2, force=True)
            self.call_after_refresh(self._restore_composer_focus, thread_id)
            return
        await self._send_attachment(thread_id, path, image=kind == "image")

    async def _send_attachment(self, thread_id: str, path: str, *, image: bool) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._selected_id != thread_id
            or self._sending
            or self._transferring
        ):
            return
        label = "Image" if image else "File"
        self._transfer_generation += 1
        generation = self._transfer_generation
        self._transferring = True
        self._set_chat_chrome()
        self._set_status(
            f"Sending {label.lower()}... composer locked to prevent duplicate sends.",
            tone="busy", priority=1, force=True,
        )
        error: Exception | None = None
        try:
            try:
                async with self._backend_lock:
                    if (
                        self._shutting_down
                        or generation != self._transfer_generation
                        or self._selected_id != thread_id
                    ):
                        return
                    await self._ensure_started_locked()
                    await self.backend.send_attachment(thread_id, path, image=image)
            except Exception as exc:
                error = exc

            if (
                self._shutting_down
                or generation != self._transfer_generation
                or self._selected_id != thread_id
            ):
                return
            if error is not None:
                self._set_status(
                    f"{label} send failed: {self._exception_text(error)}. Draft kept.",
                    tone="error", priority=2, force=True,
                )
                return

            await self._refresh_conversations()
            if self._selected_id == thread_id and not self._shutting_down:
                await self._load_messages(thread_id)
            self._set_status(f"{label} sent; draft preserved.", tone="ok", priority=2, force=True)
        finally:
            if generation == self._transfer_generation:
                self._transferring = False
                if self._ui_ready and not self._shutting_down:
                    self._set_chat_chrome()
                    self.call_after_refresh(self._restore_composer_focus, thread_id)

    async def action_save_attachment(self) -> None:
        thread_id = self._action_thread("F5 save")
        if thread_id is None:
            return
        if self._rendered_thread_id != thread_id or self._loading_messages:
            self._set_status(
                "Messages are still loading; try F5 again shortly.",
                tone="busy", priority=1, force=True,
            )
            return
        # With a message selected, F5 saves exactly that message's (or
        # tile's) attachment instead of opening the picker.
        selected_message = self._message_for_cursor()
        sent_note = (
            _sent_view_once_text(selected_message)
            if selected_message is not None
            else ""
        )
        if sent_note:
            self._set_status(sent_note, tone="busy", priority=1, force=True)
            return
        if (
            selected_message is not None
            and selected_message.attachment_id
            and not selected_message.unsent
        ):
            entries = self._compute_widget_keys(self._current_messages)
            units = compute_media_groups(entries)
            selected = self._selected_entry(entries, units)
            if selected is not None:
                selected_message = entries[selected[1]][0]
            if selected_message.attachment_id and not selected_message.unsent:
                await self._open_save_destination(
                    thread_id, str(selected_message.attachment_id)
                )
                return
        attachments = [m for m in self._current_messages if m.attachment_id]
        if not attachments:
            self._set_status("No attachments in the current messages.", priority=1, force=True)
            return
        if len(attachments) == 1:
            await self._open_save_destination(thread_id, str(attachments[0].attachment_id))
            return
        await self._push_modal(
            AttachmentPicker(attachments, self._title_for(thread_id)), thread_id,
            lambda result: self._attachment_chosen(thread_id, result),
        )

    async def action_save(self) -> None:
        await self.action_save_attachment()

    async def _attachment_chosen(self, thread_id: str, result: str | None) -> None:
        if result is None:
            self._set_status("Save cancelled; draft kept.", priority=2, force=True)
            self.call_after_refresh(self._restore_composer_focus, thread_id)
            return
        if not any(m.attachment_id == result for m in self._current_messages):
            self._set_status(
                "That attachment is no longer current; refresh and try again.",
                tone="error", priority=2, force=True,
            )
            return
        await self._open_save_destination(thread_id, result)

    async def _save_suggestion(
        self,
        thread_id: str,
        attachment_id: str,
        message: Message | None,
    ) -> str:
        suggested = (
            safe_file_suggestion(caption_attachment_name(str(message.text)))
            if message is not None
            else None
        )
        if suggested:
            return suggested
        kind = (message.attachment_kind or "file") if message is not None else "file"
        cache_key = media_cache_key(thread_id, attachment_id)
        detected = self._media_detected.get(cache_key, "")
        path = self._media_ready.get(cache_key)
        if path is None:
            cached = media_cache_path(thread_id, attachment_id)
            path = cached if cached.exists() else None
        data = b""
        if path is not None:
            try:
                def read_prefix() -> bytes:
                    with path.open("rb") as stream:
                        return stream.read(32)

                data = await run_off_ui(read_prefix)
            except OSError:
                pass

        extension = ""
        if data.startswith(b"\xff\xd8\xff"):
            extension = ".jpg"
        elif data.startswith(b"\x89PNG\r\n\x1a\n"):
            extension = ".png"
        elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            extension = ".webp"
        elif data.startswith((b"GIF87a", b"GIF89a")):
            extension = ".gif"
        elif data[4:8] == b"ftyp":
            if kind == "audio" or detected == "audio":
                extension = ".m4a"
            elif data[8:12] == b"qt  ":
                extension = ".mov"
            else:
                extension = ".mp4"
        elif data.startswith(b"OggS"):
            extension = ".ogv" if kind == "video" else ".opus"
        elif data.startswith(b"fLaC"):
            extension = ".flac"
        elif data.startswith(b"ID3") or (
            len(data) >= 2 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0
        ):
            extension = ".mp3"
        elif data.startswith(b"RIFF") and data[8:12] == b"WAVE":
            extension = ".wav"
        elif data.startswith(b"\x1a\x45\xdf\xa3"):
            extension = ".webm"
        elif detected == "gif":
            extension = ".gif"
        elif detected == "image":
            extension = ".jpg"
        elif detected == "video":
            extension = ".mp4"
        elif detected == "audio":
            extension = ".m4a"
        if not extension:
            # No magic bytes and no known type: still name the attachment by
            # the kind we know it has.
            if kind == "image" or detected == "image":
                return "photo"
            if kind == "video" or detected == "video":
                return "video"
            if kind == "audio" or detected == "audio":
                return "voice"
            return "attachment"

        if extension == ".gif" and (detected == "gif" or data.startswith((b"GIF87a", b"GIF89a"))):
            base = "animation"
        elif kind == "image" or detected == "image":
            base = "photo"
        elif kind == "video" or detected == "video":
            base = "video"
        elif kind == "audio" or detected == "audio":
            base = "voice"
        else:
            base = "attachment"
        return safe_file_suggestion(base + extension) or "attachment"

    async def _open_save_destination(
        self,
        thread_id: str,
        attachment_id: str,
        *,
        suggested_path: Path | None = None,
        taken: bool = False,
    ) -> None:
        message = next(
            (
                m
                for m in self._current_messages
                if str(m.attachment_id) == str(attachment_id)
            ),
            None,
        )
        downloads = downloads_folder()
        if suggested_path is None:
            name = await self._save_suggestion(thread_id, attachment_id, message)
            suggested_path = downloads / name
        suggested_path = next_free_path(
            Path(os.path.abspath(os.path.expanduser(suggested_path)))
        )
        note = (
            f"That name is taken; press Enter to save as {suggested_path.name}"
            if taken
            else ""
        )
        await self._push_modal(
            TransferDialog(
                "save",
                self._title_for(thread_id),
                suggested_path=display_path(suggested_path),
                downloads_dir=downloads,
                note=note,
            ),
            thread_id,
            lambda path: self._download_closed(thread_id, attachment_id, path),
        )

    async def _download_closed(self, thread_id: str, attachment_id: str, path: str | None) -> None:
        if path is None:
            self._set_status("Save cancelled; draft kept.", priority=2, force=True)
            self.call_after_refresh(self._restore_composer_focus, thread_id)
            return
        if not any(m.attachment_id == attachment_id for m in self._current_messages):
            self._set_status(
                "That attachment is no longer current; refresh and try again.",
                tone="error", priority=2, force=True,
            )
            return
        await self._download_attachment(thread_id, attachment_id, path)

    async def _download_attachment(self, thread_id: str, attachment_id: str, path: str) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._selected_id != thread_id
            or self._sending
            or self._transferring
        ):
            return
        self._transfer_generation += 1
        generation = self._transfer_generation
        self._transferring = True
        self._set_chat_chrome()
        self._set_status("Saving attachment...", tone="busy", priority=1, force=True)
        error: Exception | None = None
        retry_path: Path | None = None
        try:
            try:
                async with self._backend_lock:
                    if (
                        self._shutting_down
                        or generation != self._transfer_generation
                        or self._selected_id != thread_id
                    ):
                        return
                    await self._ensure_started_locked()
                    await self.backend.download(thread_id, attachment_id, path)
            except Exception as exc:
                if _download_path_taken(exc, Path(path)):
                    retry_path = next_free_path(Path(path))
                else:
                    error = exc

            if (
                self._shutting_down
                or generation != self._transfer_generation
                or self._selected_id != thread_id
            ):
                return
            if error is not None:
                self._set_status(
                    f"Save failed: {self._exception_text(error)}",
                    tone="error", priority=2, force=True,
                )
                return
            if retry_path is None:
                self._set_status(f"Attachment saved to {path}", tone="ok", priority=2, force=True)
        finally:
            if generation == self._transfer_generation:
                self._transferring = False
                if self._ui_ready and not self._shutting_down:
                    self._set_chat_chrome()
                    self.call_after_refresh(self._restore_composer_focus, thread_id)
        if (
            retry_path is not None
            and not self._shutting_down
            and self._selected_id == thread_id
        ):
            # The exclusive backend create won the race.  Ask before saving
            # under a new name; never retry the taken path automatically.
            await self._open_save_destination(
                thread_id,
                attachment_id,
                suggested_path=retry_path,
                taken=True,
            )

    def action_search(self) -> None:
        if self._shutting_down or self._modal_depth:
            return
        if self._selected_id is not None:
            self._clear_message_selection()
            self._save_draft()
            if self._width < self.NARROW_WIDTH:
                # The chat stays open underneath, but the inbox and its
                # search field must be on screen so typing is visible.
                self.screen.set_class(True, "searching")
        self._set_status(
            "Search conversations; Enter opens the highlighted match.",
            priority=1, force=True,
        )
        self.query_one("#search", SearchInput).focus()

    def _search_focused(self) -> bool:
        focused = self.focused
        return focused is not None and focused.id == "search"

    def _leave_search_view(self) -> None:
        """Close the narrow search overlay and return to the open chat."""
        self.screen.set_class(False, "searching")
        thread_id = self._selected_id
        composer = self.query_one("#composer", Input)
        if (
            thread_id is not None
            and not composer.disabled
            and not self._modal_depth
            and not self._sending
            and not self._transferring
        ):
            composer.focus()
            self._set_status(
                f"{self._title_for(thread_id)}. Enter sends; Esc goes back.",
                priority=1, force=True,
            )

    def _handle_search_move(self, key: str) -> bool:
        """Up/Down in the search field move the highlighted conversation."""
        if self._shutting_down or self._modal_depth or not self._ui_ready:
            return False
        inbox = self.query_one("#inbox", InboxListView)
        count = len(self._visible_conversations)
        if count == 0:
            return False
        current = inbox.index if inbox.index is not None else 0
        index = current + (1 if key == "down" else -1)
        index = max(0, min(index, count - 1))
        if index == current:
            return True
        inbox.index = index
        self._highlighted_id = str(self._visible_conversations[index].id)
        return True

    def action_back(self) -> None:
        if self._shutting_down or self._modal_depth:
            return
        if self._audio_player is not None:
            self._stop_audio()
            return
        if self._inline_player is not None:
            self._stop_inline()
            return
        if self._message_cursor_id is not None:
            self._exit_message_selection()
            return
        if self.screen.has_class("searching"):
            self._leave_search_view()
            return
        composer_focused = (
            self.focused is not None and self.focused.id == "composer"
        )
        # Only Esc from the composer clears staged items; the shortcut bar
        # shows "Esc clear" exactly then.  Any other navigation keeps them.
        if (
            composer_focused
            and self._selected_id is not None
            and self._staging.has_items(self._selected_id)
        ):
            if self._sending or self._transferring:
                self._set_status("Still sending; staged items cannot be cleared now.", tone="busy", priority=2, force=True)
                return
            self._staging.clear_thread(self._selected_id)
            self._sync_staging_strip(preserve_pin=False)
            if not self._sending and not self._transferring:
                self.query_one("#composer", Input).focus()
            self._set_status("Staged attachments cleared; draft preserved.", priority=2, force=True)
            return
        if composer_focused and self._reply_target is not None:
            self._save_draft()
            self._clear_reply_target()
            if self._selected_id is not None:
                self.query_one("#composer", Input).focus()
            self._set_status("Reply cancelled; draft preserved.", priority=2, force=True)
            return
        if self._selected_id is not None:
            self._save_draft()
            # The reply target is a per-chat draft too: park it with the
            # text so reopening the chat restores both.
            self._reply_target = None
            self._update_reply_bar()
            self._clear_message_selection()
            self._modal_generation += 1
            self._reset_media_culling(self._selected_id)
            self._selected_id = None
            self._clipboard_generation += 1
            self._sync_staging_strip(preserve_pin=False)
            self._message_generation += 1
            self._history_generation += 1
            self._media_queue.clear()
            self._media_queue_thread = None
            self._history_gesture_failed = False
            self._history_pin_deferred = False
            self._set_composer_value("")
            self._render_welcome()
            self._set_chat_chrome()
            self._set_status("Inbox. Enter opens a chat; / searches.", priority=1, force=True)
            self.query_one("#inbox", ListView).focus()
            return
        search = self.query_one("#search", Input)
        if search.value:
            search.value = ""
        self.query_one("#inbox", ListView).focus()

    async def action_refresh(self) -> None:
        if self._first_refresh_running:
            self._set_status(
                "Still connecting; the first refresh is already running.",
                tone="busy", priority=1, force=True,
            )
            return
        await self._refresh_all(manual=True)

    async def on_list_view_selected(self, event: ListView.Selected) -> None:
        if event.list_view.id != "inbox":
            return
        item = event.item
        if not isinstance(item, ConversationItem):
            return
        if item.conversation_id not in {
            str(c.id) for c in self._visible_conversations
        }:
            return
        await self._open_conversation(item.conversation_id)

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        if event.list_view.id != "inbox":
            return
        if isinstance(event.item, ConversationItem):
            self._highlighted_id = event.item.conversation_id

    async def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "search":
            # Editing the query restarts the highlight at the first match.
            await self._rebuild_inbox(reset_highlight=True)
            return
        if event.input.id != "composer":
            return
        if (
            self._pending_composer_values
            and event.value == self._pending_composer_values[0]
        ):
            self._pending_composer_values.pop(0)
            self._refresh_meta_ai_hint()
            return
        composer = self.query_one("#composer", Input)
        if event.value != composer.value or self._selected_id is None:
            return
        if event.value:
            self._drafts[self._selected_id] = event.value
        else:
            self._drafts.pop(self._selected_id, None)
        self._refresh_meta_ai_hint()

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "search":
            filtered = self._filtered_conversations()
            if not filtered:
                self._set_status(
                    "No conversation matches. Edit the search or press Ctrl+r.",
                    tone="error", priority=2, force=True,
                )
                return
            ids = [str(conversation.id) for conversation in filtered]
            # Enter opens the highlighted match, not always the first one.
            target = self._highlighted_id if self._highlighted_id in ids else ids[0]
            await self._open_conversation(target)
            return
        if event.input.id == "composer":
            if (
                self._send_submission_active
                or self._sending
                or self._transferring
                or event.time < self._send_submission_finished_at
            ):
                return
            self._send_submission_active = True
            self._sending = True
            thread_id = self._selected_id
            self.query_one("#composer", Input).disabled = True
            self.run_worker(
                self._send_submission(thread_id),
                name="m-tui-send-submission",
                exclusive=False,
                exit_on_error=False,
            )


__all__ = ["MessengerApp", "ConversationView", "MessageWidget"]
