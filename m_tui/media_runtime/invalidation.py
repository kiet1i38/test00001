from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from m_tui.media import delete_cached_media, media_cache_key
from m_tui.models import Message
from m_tui.runtime import RuntimeResources
from m_tui.state.downloads import DownloadsState
from m_tui.state.media import MediaState
from m_tui.state.thumbnails import ThumbnailsState
from m_tui.state.viewport import ViewportState

if TYPE_CHECKING:
    from m_tui.controllers.playback import PlaybackController
    from m_tui.controllers.viewer import ViewerController
    from m_tui.media_runtime.size_cache import SizeCacheController


@dataclass(kw_only=True, eq=False, repr=False)
class InvalidationController:
    downloads: DownloadsState
    media_state: MediaState
    playback: PlaybackController = field(init=False)
    resources: RuntimeResources
    size_cache: SizeCacheController
    thumbnails: ThumbnailsState
    viewer: ViewerController = field(init=False)
    viewport_state: ViewportState

    def _invalidate_media_for_unsent(self, thread_id: str, message: Message) -> None:
        """delete cached media using the PREVIOUS attachment ids."""
        if not message.attachment_id:
            return
        self.viewer._close_media_viewer_for_unsent(thread_id, str(message.id))
        cache_key = media_cache_key(thread_id, str(message.attachment_id))
        player = self.resources._inline_player
        if player is not None and player.thread_id == thread_id and player.cache_key == cache_key:
            self.playback._stop_inline()
        audio = self.resources._audio_player
        if audio is not None and audio.thread_id == thread_id and audio.cache_key == cache_key:
            self.playback._stop_audio(restore=False)
        delete_cached_media(thread_id, str(message.attachment_id))
        self.resources._media_size_cache.discard(cache_key)
        self.media_state.media_learned_sizes.discard(cache_key)
        self.size_cache._schedule_media_size_flush()
        self.media_state.media_ready.pop(cache_key, None)
        self.media_state.media_images.pop(cache_key, None)
        self.media_state.media_poster.pop(cache_key, None)
        self.media_state.media_poster_images.pop(cache_key, None)
        self.media_state.media_poster_failed.discard(cache_key)
        self.media_state.media_duration.pop(cache_key, None)
        self.media_state.media_detected.pop(cache_key, None)
        self.downloads.media_failed.discard(cache_key)
        self.downloads.media_errors.pop(cache_key, None)
        self.downloads.media_download_attempts.pop(cache_key, None)
        self.downloads.media_retry_pending.pop(cache_key, None)
        self.downloads.media_manual_retry.discard(cache_key)
        self.downloads.media_loading.discard(cache_key)
        self.media_state.media_image_loading.discard(cache_key)
        self.downloads.media_queue[:] = [
            entry for entry in self.downloads.media_queue if entry[2] != cache_key
        ]
        self.viewport_state.media_wanted.discard(cache_key)
        self.viewport_state.media_active.discard(cache_key)
        self.viewport_state.media_manual_wanted.discard(cache_key)
        self.media_state.media_decoded_bytes.pop(cache_key, None)
        self.media_state.media_decode_box.pop(cache_key, None)
        self.media_state.media_last_wanted.pop(cache_key, None)
        for item_key in list(self.viewport_state.media_cell_sizes):
            if item_key[0] == cache_key:
                self.viewport_state.media_cell_sizes.pop(item_key, None)
        for item_key in list(self.viewport_state.pending_media_boxes):
            if item_key[0] == cache_key:
                self.viewport_state.pending_media_boxes.pop(item_key, None)
        self.viewport_state.media_displayed = {
            item_key for item_key in self.viewport_state.media_displayed if item_key[0] != cache_key
        }
        for widget_key in list(
            self.viewport_state.media_wanted_widgets
            | self.viewport_state.media_active_widgets
            | self.viewport_state.media_manual_widgets
        ):
            if widget_key[:2] == (str(message.id), str(message.attachment_id)):
                self.viewport_state.media_wanted_widgets.discard(widget_key)
                self.viewport_state.media_active_widgets.discard(widget_key)
                self.viewport_state.media_manual_widgets.discard(widget_key)
        self.media_state.media_load_tokens.pop(cache_key, None)
        self.thumbnails.reply_thumbs.pop(cache_key, None)
        self.thumbnails.reply_thumb_targets.pop(cache_key, None)
        for box_key in [key for key in self.thumbnails.reply_thumb_boxes if key[0] == cache_key]:
            self.thumbnails.reply_thumb_boxes.pop(box_key, None)
        self.thumbnails.reply_thumb_failed.discard(cache_key)
        self.thumbnails.reply_thumb_loading.pop(cache_key, None)
        self.thumbnails.reply_thumb_active.discard(cache_key)
        worker = self.resources._media_decode_workers.pop(cache_key, None)
        if worker is not None:
            worker.cancel()
        self.media_state.media_decode_threads.pop(cache_key, None)
