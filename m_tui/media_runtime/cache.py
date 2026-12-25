from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from PIL import Image as PILImage

from m_tui.state.conversation import ConversationState
from m_tui.state.media import MediaState
from m_tui.ui.ports import CachePorts

if TYPE_CHECKING:
    from m_tui.controllers.memory import MemoryController
    from m_tui.media_runtime.presentation import PresentationController
    from m_tui.media_runtime.reply_thumbnails import ReplyThumbnailsController
    from m_tui.media_runtime.viewport import ViewportController
    from m_tui.rendering.terminal_runtime import TerminalImagesRenderer


@dataclass(kw_only=True, eq=False, repr=False)
class CacheController:
    conversation_state: ConversationState
    media_state: MediaState
    memory: MemoryController
    presentation: PresentationController = field(init=False)
    reply_thumbnails: ReplyThumbnailsController
    terminal_images: TerminalImagesRenderer
    ui: CachePorts
    viewport: ViewportController = field(init=False)

    @staticmethod
    def _decoded_image_size(image: PILImage.Image) -> int:
        return image.width * image.height * len(image.getbands())

    def _store_decoded_image(self, cache_key: str, image: PILImage.Image, *, poster: bool) -> None:
        if poster:
            self.media_state.media_images.pop(cache_key, None)
            self.media_state.media_poster_images[cache_key] = image
            self.media_state.media_poster_failed.discard(cache_key)
        else:
            self.media_state.media_poster_images.pop(cache_key, None)
            self.media_state.media_images[cache_key] = image
        self.media_state.media_decoded_bytes[cache_key] = self._decoded_image_size(image)

    def _evict_decoded_images_lru(self, keep_key: str | None = None) -> None:
        """Compatibility name for the shared wanted-aware byte budget."""
        self._evict_decoded_images()

    def _evict_decoded_images(self) -> None:
        """Evict non-wanted decodes, least recently wanted first.

        Photos and posters share one 96 MiB budget. If wanted items alone
        exceed it they are all retained rather than causing an evict/reload
        loop. Disk files remain cached and are never removed here.
        """
        self.reply_thumbnails._evict_reply_thumbs()
        keys = list(
            dict.fromkeys([*self.media_state.media_images, *self.media_state.media_poster_images])
        )
        total = 0
        for cache_key in keys:
            image = self.media_state.media_images.get(
                cache_key
            ) or self.media_state.media_poster_images.get(cache_key)
            if image is None:
                continue
            size = self.media_state.media_decoded_bytes.get(cache_key)
            if size is None:
                size = self._decoded_image_size(image)
                self.media_state.media_decoded_bytes[cache_key] = size
            total += size
        if total <= self.ui.get_MAX_DECODED_IMAGE_BYTES():
            return
        protected = self.viewport._media_protected_keys()
        candidates = sorted(
            (key for key in keys if key not in protected),
            key=lambda key: (self.media_state.media_last_wanted.get(key, 0), key),
        )
        victims: list[str] = []
        for cache_key in candidates:
            if total <= self.ui.get_MAX_DECODED_IMAGE_BYTES():
                break
            size = self.media_state.media_decoded_bytes.get(cache_key, 0)
            self.media_state.media_images.pop(cache_key, None)
            self.media_state.media_poster_images.pop(cache_key, None)
            self.media_state.media_decoded_bytes.pop(cache_key, None)
            total -= size
            victims.append(cache_key)
        thread_id = self.conversation_state.selected_id
        if thread_id is not None:
            for cache_key in victims:
                self.presentation._refresh_media_item(thread_id, cache_key)
        if victims:
            self.terminal_images._prune_sixel_cache()
            self.memory._schedule_malloc_trim()
