from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from PIL import Image as PILImage

from m_tui.media import run_off_ui
from m_tui.media_render import (
    PreparedImage,
    PreparedSegmentRenderable,
    PreparedTGPRenderable,
    allocate_tgp_image_id,
    is_tgp_renderable,
)
from m_tui.rendering.terminal_images import (
    _SIXEL_BAND_CACHE,
    _cleanup_image_widget,
    _FastSixelImpl,
    _safe_tgp_delete,
)
from m_tui.runtime import RuntimeResources
from m_tui.state.lifecycle import LifecycleState
from m_tui.state.media import MediaState
from m_tui.state.playback import PlaybackState
from m_tui.state.thumbnails import ThumbnailsState
from m_tui.ui.ports import TextualPorts
from m_tui.ui.widgets.image import ImageWidget

if TYPE_CHECKING:
    from m_tui.media_runtime.reply_thumbnails import ReplyThumbnailsController


@dataclass(kw_only=True, eq=False, repr=False)
class TerminalImagesRenderer:
    lifecycle: LifecycleState
    media_state: MediaState
    playback_state: PlaybackState
    reply_thumbnails: ReplyThumbnailsController = field(init=False)
    resources: RuntimeResources
    thumbnails: ThumbnailsState
    ui: TextualPorts

    def _prepare_image_widget(self, widget: ImageWidget) -> None:
        """Start off-thread scaling/encoding for one mounted media slot."""
        image = widget._image
        if self.lifecycle.shutting_down or not isinstance(image, PILImage.Image):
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
        worker = self.ui.run_worker(
            self._do_prepare_image_widget(widget, image, cell_size, key, token),
            name="m-tui-image-render",
            exclusive=False,
            exit_on_error=False,
        )
        widget._prepare_worker = worker
        self.resources._image_prepare_workers[(id(widget), token)] = worker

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
                and not self.lifecycle.shutting_down
            )

        try:
            async with self.resources._decode_slots:
                image_id = (
                    allocate_tgp_image_id() if is_tgp_renderable(widget._Renderable) else None
                )
                prepared = await run_off_ui(
                    self.ui.get_prepare_image_renderable(),
                    image,
                    cell_size,
                    widget._Renderable,
                    image_id=image_id,
                )
            if not current():
                return
            if prepared.is_tgp:
                self._transmit_prepared_tgp(widget, prepared, key, token, current)
            else:
                renderable = PreparedSegmentRenderable(prepared.segments or (), prepared.cell_size)
                self._finish_image_preparation(widget, key, token, renderable)
        except Exception:
            if current():
                widget._prepare_inflight_key = None
                widget.set_placeholder_text(widget._error_text)
        finally:
            self.resources._image_prepare_workers.pop(worker_key, None)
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
            self.ui.install_cleanup(renderable)
        except Exception:
            pass
        widget.set_placeholder_text("")
        widget.refresh(layout=False)

    def _write_terminal(self, sequence: str) -> None:
        driver = self.ui.driver()
        if driver is not None:
            driver.write(sequence)
            return
        import sys

        if sys.__stdout__ is not None:
            sys.__stdout__.write(sequence)

    def _flush_terminal(self) -> None:
        driver = self.ui.driver()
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
        renderable = PreparedTGPRenderable(image_id, prepared.pixel_size, prepared.cell_size)
        self._finish_image_preparation(widget, key, token, renderable)

    def _enter_sixel_fast_scroll(self) -> None:
        """Switch Sixel tiles to instant half-block during active wheel scroll."""
        if not self.playback_state.sixel_graphics or self.lifecycle.shutting_down:
            return
        self.playback_state.sixel_fast_scroll = True
        if self.resources._sixel_settle_timer is not None:
            self.resources._sixel_settle_timer.stop()
        self.resources._sixel_settle_timer = self.ui.set_timer(0.11, self._exit_sixel_fast_scroll)

    def _exit_sixel_fast_scroll(self) -> None:
        self.resources._sixel_settle_timer = None
        if not self.playback_state.sixel_fast_scroll:
            return
        self.playback_state.sixel_fast_scroll = False
        if self.lifecycle.shutting_down or not self.lifecycle.ui_ready:
            return
        view = self.ui._mounted_conversation()
        if view is None:
            return
        for impl in view.query(_FastSixelImpl):
            if impl.is_mounted:
                impl.refresh(layout=False)

    def _prune_sixel_cache(self) -> None:
        """Drop Sixel band entries whose source PIL image is no longer cached."""
        if not _SIXEL_BAND_CACHE:
            return
        live_ids = {id(img) for img in self.media_state.media_images.values()}
        live_ids.update(id(img) for img in self.media_state.media_poster_images.values())
        live_ids.update(id(img) for _box, img in self.thumbnails.reply_thumbs.values())
        stale = [key for key in _SIXEL_BAND_CACHE if key[0] not in live_ids]
        for key in stale:
            _SIXEL_BAND_CACHE.pop(key, None)

    def _resend_image_widgets(self) -> None:
        """Reprepare existing slots after mpv cleared the terminal."""
        if self.lifecycle.shutting_down or self.ui._mounted_conversation() is None:
            return
        for widget in self.resources._message_widgets.values():
            if widget._inline_widget is not None:
                continue
            slot = widget._image_widget or widget._media_placeholder
            if slot is not None and widget._media_image is not None:
                slot.reset_transmission()
        for host in self.reply_thumbnails._reply_thumb_hosts():
            strip = host._reply_thumb_strip
            if strip is None:
                continue
            for slot in strip.slots:
                if slot._image is not None:
                    slot.reset_transmission()
