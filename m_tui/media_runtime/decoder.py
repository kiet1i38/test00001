from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image as PILImage

from m_tui.media import (
    INLINE_IMAGE_HEADROOM,
    MediaError,
    extract_poster_frame,
    inline_image_max_px,
    media_cache_key,
    poster_cache_path,
    read_display_pixel_size,
    run_off_ui,
)
from m_tui.runtime import RuntimeResources
from m_tui.state.conversation import ConversationState
from m_tui.state.downloads import DownloadsState
from m_tui.state.lifecycle import LifecycleState
from m_tui.state.media import MediaState
from m_tui.state.viewport import ViewportState
from m_tui.ui.ports import TextualPorts

if TYPE_CHECKING:
    from m_tui.media_runtime.cache import CacheController
    from m_tui.media_runtime.presentation import PresentationController
    from m_tui.media_runtime.size_cache import SizeCacheController
    from m_tui.media_runtime.viewport import ViewportController
    from m_tui.ui.status import StatusController


def _shrink_image(image: PILImage.Image, box: tuple[int, int]) -> PILImage.Image:
    """A copy of ``image`` at most ``box`` pixels; the source is untouched."""
    small = image.copy()
    small.thumbnail((max(1, box[0]), max(1, box[1])))
    return small


@dataclass(kw_only=True, eq=False, repr=False)
class DecoderController:
    cache: CacheController
    conversation_state: ConversationState
    downloads: DownloadsState
    lifecycle: LifecycleState
    media_state: MediaState
    presentation: PresentationController = field(init=False)
    resources: RuntimeResources
    size_cache: SizeCacheController
    status: StatusController = field(init=False)
    ui: TextualPorts
    viewport: ViewportController = field(init=False)
    viewport_state: ViewportState

    def _load_media_image_off_thread(
        self,
        cache_key: str,
        *,
        thread_id: str | None = None,
        attachment_id: str | None = None,
    ) -> None:
        """Decode one wanted display image or poster off the UI thread."""
        path = self.media_state.media_ready.get(cache_key)
        thread_id = thread_id or self.conversation_state.selected_id
        if (
            path is None
            or thread_id is None
            or thread_id != self.conversation_state.selected_id
            or not self.viewport._media_row_wanted(cache_key)
            or cache_key in self.media_state.media_image_loading
            or self.lifecycle.shutting_down
        ):
            return
        self.media_state.media_image_loading.add(cache_key)
        self.media_state.media_decode_threads[cache_key] = thread_id
        self.media_state.media_load_token_counter += 1
        token = self.media_state.media_load_token_counter
        self.media_state.media_load_tokens[cache_key] = token
        worker = self.ui.run_worker(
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
        self.resources._media_decode_workers[cache_key] = worker

    def _media_needed_px(self, cache_key: str) -> tuple[int, int] | None:
        """Pixel box to decode this attachment at: the largest cell box it is
        shown in, times the real cell pixel size, plus headroom.

        Capped at the inline maximum.  Returns None when no cell box is
        known yet (first layout pending); callers then use the inline
        maximum, which is always >= any later needed box.
        """
        boxes = [
            size
            for key, size in self.viewport_state.media_cell_sizes.items()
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
        box = self.media_state.media_decode_box.get(cache_key)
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
        async with self.resources._decode_slots:
            if target is not None:
                img = await run_off_ui(self.ui.get_load_display_image(), path, target[0], target[1])
            else:
                img = await run_off_ui(self.ui.get_load_display_image(), path)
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
        thread_id = thread_id or self.conversation_state.selected_id
        detected = self.media_state.media_detected.get(cache_key, "image")

        def current() -> bool:
            return bool(
                token is None
                or (
                    self.media_state.media_load_tokens.get(cache_key) == token
                    and thread_id == self.conversation_state.selected_id
                    and not self.lifecycle.shutting_down
                )
            )

        try:
            if detected in {"gif", "video"}:
                if not current() or not self.viewport._media_row_wanted(cache_key):
                    return
                poster_path = self.media_state.media_poster.get(cache_key)
                if poster_path is None and thread_id is not None and attachment_id is not None:
                    if (
                        self.media_state.media_duration.get(cache_key) is None
                        and self.ui.ffmpeg_available()
                    ):
                        try:
                            self.media_state.media_duration[cache_key] = await run_off_ui(
                                self.ui.get_probe_video_duration(), path
                            )
                        except MediaError:
                            pass
                    poster_path = poster_cache_path(thread_id, attachment_id)
                    if not poster_path.exists():
                        await run_off_ui(extract_poster_frame, path, poster_path)
                    self.media_state.media_poster[cache_key] = poster_path
                if poster_path is not None and poster_path.exists():
                    try:
                        poster_img, box = await self._decode_display_image(poster_path, cache_key)
                        try:
                            source_size = await run_off_ui(read_display_pixel_size, poster_path)
                        except MediaError:
                            source_size = poster_img.size
                        if current():
                            self.size_cache._learn_media_pixel_size(cache_key, source_size)
                            self.media_state.media_decode_box[cache_key] = box
                            self.cache._store_decoded_image(cache_key, poster_img, poster=True)
                            self.cache._evict_decoded_images()
                    except Exception:
                        if current():
                            self.media_state.media_poster_failed.add(cache_key)
            else:
                img, box = await self._decode_display_image(path, cache_key)
                try:
                    source_size = await run_off_ui(read_display_pixel_size, path)
                except MediaError:
                    source_size = img.size
                if current():
                    self.size_cache._learn_media_pixel_size(cache_key, source_size)
                    self.media_state.media_decode_box[cache_key] = box
                    self.cache._store_decoded_image(cache_key, img, poster=False)
                    self.cache._evict_decoded_images()
        except Exception as exc:
            if current():
                if detected in {"gif", "video"}:
                    self.media_state.media_poster_failed.add(cache_key)
                else:
                    self.downloads.media_failed.add(cache_key)
                    self.downloads.media_errors[cache_key] = self.status._exception_text(exc)
        finally:
            if token is None or self.media_state.media_load_tokens.get(cache_key) == token:
                self.media_state.media_load_tokens.pop(cache_key, None)
                self.media_state.media_image_loading.discard(cache_key)
                self.media_state.media_decode_threads.pop(cache_key, None)
                self.resources._media_decode_workers.pop(cache_key, None)
                if thread_id is not None:
                    self.presentation._refresh_media_item(thread_id, cache_key)

    def _load_poster_image_off_thread(self, cache_key: str) -> None:
        """Compatibility wrapper; posters use the same decode path/budget."""
        thread_id = (
            self.media_state.media_decode_threads.get(cache_key)
            or self.conversation_state.selected_id
        )
        attachment_id = next(
            (
                str(message.attachment_id)
                for message in self.conversation_state.current_messages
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
        thread_id = self.conversation_state.selected_id
        try:
            img = await run_off_ui(self.ui.get_load_display_image(), poster_path)
            try:
                source_size = await run_off_ui(read_display_pixel_size, poster_path)
            except MediaError:
                source_size = img.size
            self.size_cache._learn_media_pixel_size(cache_key, source_size)
            self.cache._store_decoded_image(cache_key, img, poster=True)
            self.cache._evict_decoded_images()
        except Exception:
            self.media_state.media_poster_failed.add(cache_key)
        finally:
            self.media_state.media_image_loading.discard(cache_key)
            if thread_id is not None:
                self.presentation._refresh_media_item(thread_id, cache_key)
