from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from m_tui.media import media_cache_key
from m_tui.media_runtime.policy import _MEDIA_WORK_WINDOW
from m_tui.reply_thumb import ReplyThumbHost
from m_tui.runtime import RuntimeResources
from m_tui.state.conversation import ConversationState
from m_tui.state.downloads import DownloadsState
from m_tui.state.history import HistoryState
from m_tui.state.lifecycle import LifecycleState
from m_tui.state.media import MediaState
from m_tui.state.playback import PlaybackState
from m_tui.state.thumbnails import ThumbnailsState
from m_tui.state.viewport import ViewportState
from m_tui.ui.ports import TextualPorts

from .priority import prioritize

if TYPE_CHECKING:
    from m_tui.controllers.history import HistoryController
    from m_tui.controllers.playback import PlaybackController
    from m_tui.controllers.scroll import ScrollController
    from m_tui.controllers.selection import SelectionController
    from m_tui.media_runtime.cache import CacheController
    from m_tui.media_runtime.layout import LayoutController
    from m_tui.media_runtime.presentation import PresentationController
    from m_tui.media_runtime.reply_thumbnails import ReplyThumbnailsController
    from m_tui.rendering.layout import LayoutRenderer


@dataclass(kw_only=True, eq=False, repr=False)
class ViewportController:
    cache: CacheController
    conversation_state: ConversationState
    downloads: DownloadsState
    history: HistoryController
    history_state: HistoryState
    layout: LayoutRenderer
    lifecycle: LifecycleState
    media_layout: LayoutController = field(init=False)
    media_state: MediaState
    playback: PlaybackController = field(init=False)
    playback_state: PlaybackState
    presentation: PresentationController = field(init=False)
    reply_thumbnails: ReplyThumbnailsController
    resources: RuntimeResources
    scroll: ScrollController
    selection: SelectionController
    thumbnails: ThumbnailsState
    ui: TextualPorts
    viewport_state: ViewportState

    def _media_widget_wanted(self, widget_key: tuple[str, str, int], cache_key: str) -> bool:
        if widget_key in self.viewport_state.media_active_widgets:
            return True
        if widget_key in self.viewport_state.media_manual_widgets:
            return True
        if widget_key == self.playback_state.media_viewer_widget:
            return True
        player = self.resources._inline_player
        if (
            player is not None
            and not player.stopped
            and player.thread_id == self.conversation_state.selected_id
            and player.cache_key == cache_key
            and player.message_widget.widget_key == widget_key
        ):
            return True
        audio = self.resources._audio_player
        return bool(
            audio is not None
            and not audio.stopped
            and audio.thread_id == self.conversation_state.selected_id
            and audio.cache_key == cache_key
            and audio.widget_key == widget_key
        )

    def _media_row_wanted(self, cache_key: str) -> bool:
        """True when a media row, not a reply thumbnail, wants this key.

        Only rows are decoded at row size; a key wanted just by a thumbnail
        may still be downloaded, revalidated and get its poster file.
        """
        if (
            cache_key in self.viewport_state.media_active
            or cache_key in self.viewport_state.media_manual_wanted
        ):
            return True
        if cache_key == self.playback_state.media_viewer_key:
            return True
        player = self.resources._inline_player
        if (
            player is not None
            and not player.stopped
            and player.thread_id == self.conversation_state.selected_id
            and player.cache_key == cache_key
        ):
            return True
        audio = self.resources._audio_player
        return bool(
            audio is not None
            and not audio.stopped
            and audio.thread_id == self.conversation_state.selected_id
            and audio.cache_key == cache_key
        )

    def _media_key_wanted(self, cache_key: str) -> bool:
        """True when this key may start work in the current layout pass."""
        return self._media_row_wanted(cache_key) or cache_key in self.thumbnails.reply_thumb_active

    def _media_protected_keys(self) -> set[str]:
        keys = self.viewport_state.media_wanted | self.viewport_state.media_manual_wanted
        if self.playback_state.media_viewer_key is not None:
            keys.add(self.playback_state.media_viewer_key)
        player = self.resources._inline_player
        if (
            player is not None
            and not player.stopped
            and player.thread_id == self.conversation_state.selected_id
        ):
            keys.add(player.cache_key)
        audio = self.resources._audio_player
        if (
            audio is not None
            and not audio.stopped
            and audio.thread_id == self.conversation_state.selected_id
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
        if not self.lifecycle.ui_ready or self.lifecycle.shutting_down:
            return
        if self.resources._media_cull_timer is not None:
            self.resources._media_cull_timer.stop()
        else:
            # First call in a burst: arm the max-wait timer.
            if self.resources._media_cull_max_timer is not None:
                self.resources._media_cull_max_timer.stop()
            self.resources._media_cull_max_timer = self.ui.set_timer(
                0.3, self._media_cull_max_fired
            )
        self.resources._media_cull_timer = self.ui.set_timer(0.1, self._media_cull_timer_fired)

    def _media_cull_timer_fired(self) -> None:
        self.resources._media_cull_timer = None
        if self.resources._media_cull_max_timer is not None:
            self.resources._media_cull_max_timer.stop()
            self.resources._media_cull_max_timer = None
        if self.lifecycle.shutting_down or self.ui._mounted_conversation() is None:
            return
        self._recompute_media_wanted()

    def _media_cull_max_fired(self) -> None:
        """Max-wait fired: run the pass even if the trailing timer is pending."""
        self.resources._media_cull_max_timer = None
        if self.resources._media_cull_timer is not None:
            self.resources._media_cull_timer.stop()
            self.resources._media_cull_timer = None
        if self.lifecycle.shutting_down or self.ui._mounted_conversation() is None:
            return
        self._recompute_media_wanted()

    def _reset_media_culling(self, previous_thread: str | None) -> None:
        if self.resources._media_cull_timer is not None:
            self.resources._media_cull_timer.stop()
            self.resources._media_cull_timer = None
        if self.resources._media_cull_max_timer is not None:
            self.resources._media_cull_max_timer.stop()
            self.resources._media_cull_max_timer = None
        self.viewport_state.media_wanted.clear()
        self.viewport_state.media_wanted_widgets.clear()
        self.viewport_state.media_active.clear()
        self.viewport_state.media_active_widgets.clear()
        self.viewport_state.media_manual_wanted.clear()
        self.viewport_state.media_manual_widgets.clear()
        self.playback_state.media_viewer_key = None
        self.playback_state.media_viewer_widget = None
        self.playback_state.media_viewer_message_id = None
        self.resources._media_viewer_resume_inline = None
        self.resources._media_viewer_scroll = None
        self.resources._media_viewer_focus = None
        self.thumbnails.reply_thumbs.clear()
        self.thumbnails.reply_thumb_boxes.clear()
        self.thumbnails.reply_thumb_active.clear()
        self.thumbnails.reply_thumb_failed.clear()
        self.thumbnails.reply_thumb_loading.clear()
        if previous_thread is None:
            return
        for cache_key, thread_id in list(self.media_state.media_decode_threads.items()):
            if thread_id != previous_thread:
                continue
            self.media_state.media_load_tokens.pop(cache_key, None)
            self.media_state.media_image_loading.discard(cache_key)
            self.media_state.media_decode_threads.pop(cache_key, None)
            worker = self.resources._media_decode_workers.pop(cache_key, None)
            if worker is not None:
                worker.cancel()

    def _remember_media_cell_sizes(self) -> None:
        """Track geometry without replacing reserved boxes with render output."""
        thread_id = self.conversation_state.selected_id
        if thread_id is None or self.conversation_state.rendered_thread_id != thread_id:
            return
        view = self.ui._mounted_conversation()
        if view is None:
            return
        width = view.content_region.width or view.size.width
        if width > 0:
            self.viewport_state.media_cell_width = width
        for widget_key, widget in self.resources._message_widgets.items():
            if not widget.message.attachment_id or widget._media_cell_size is None:
                continue
            cache_key = media_cache_key(thread_id, str(widget.message.attachment_id))
            item_key = self.media_layout._media_item_key(cache_key, widget_key)
            self.viewport_state.media_cell_sizes.setdefault(item_key, widget._media_cell_size)
            self.viewport_state.media_displayed.add(item_key)

    def _recompute_media_wanted(self) -> None:
        thread_id = self.conversation_state.selected_id
        if (
            not self.lifecycle.ui_ready
            or self.lifecycle.shutting_down
            or thread_id is None
            or self.conversation_state.rendered_thread_id != thread_id
        ):
            return
        view = self.ui._mounted_conversation()
        if view is None:
            return
        viewport_height = (
            view.scrollable_content_region.height or view.content_region.height or view.size.height
        )
        if viewport_height <= 0:
            return
        widgets = list(self.resources._message_widgets.values())
        if widgets and view.virtual_size.height <= 0:
            # A freshly opened chat has no trustworthy geometry yet. Layout
            # notifications will schedule another pass; do not enqueue all.
            return
        self._remember_media_cell_sizes()
        scroll_y = view.scroll_offset.y
        viewport_bottom = scroll_y + viewport_height

        # Inline playback survives partial overlap and popup modals, but a
        # completely off-screen player is stopped and restored to its poster.
        player = self.resources._inline_player
        if player is not None and not player.stopped and not self.lifecycle.modal_depth:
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
                self.playback._stop_inline(restore=True, release_manual=True)

        # A completely off-screen audio player is stopped and reaped too.
        # Content coordinates are used: compositor regions are unreliable
        # for widgets far outside the viewport.
        audio = self.resources._audio_player
        if audio is not None and not audio.stopped and not self.lifecycle.modal_depth:
            audio_widget = self.resources._message_widgets.get(audio.widget_key)
            if audio_widget is not None:
                region = self.layout._view_region(audio_widget)
                partly_visible = region.bottom > scroll_y and region.y < viewport_bottom
                if not partly_visible:
                    self.playback._stop_audio()

        active_entries, extended_top, extended_bottom, old_active_widgets = self._prioritize_rows(
            thread_id, scroll_y, viewport_height
        )

        hosts, thumb_keys = self._prioritize_replies(
            scroll_y, viewport_height, extended_top, extended_bottom
        )

        priority = self._prioritize_downloads(thread_id, active_entries, thumb_keys)

        affected_widgets = (
            old_active_widgets
            | self.viewport_state.media_active_widgets
            | self.viewport_state.media_manual_widgets
        )
        if self.playback_state.media_viewer_widget is not None:
            affected_widgets.add(self.playback_state.media_viewer_widget)
        view_height = view.content_region.height or viewport_height
        # Exact bottom test: after the user scrolls up even one notch, the
        # view must not be re-pinned.  A 2-row tolerance would match one
        # wheel notch and snap the view back to the end.
        was_at_bottom = not self.selection._selection_owns_scroll() and (
            view.is_pinned or scroll_y >= view.max_scroll_y
        )
        if not was_at_bottom:
            for widget_key in affected_widgets:
                widget = self.resources._message_widgets.get(widget_key)
                if widget is not None and widget.virtual_region.bottom <= scroll_y:
                    self.history._capture_history_hold(thread_id)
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
            self.presentation._media_display_for(message, widget_key=widget_key)
        self.downloads.media_queue.sort(key=lambda entry: priority.get(entry[2], len(priority)))
        for widget_key, widget in list(self.resources._message_widgets.items()):
            if widget_key in affected_widgets:
                self.presentation._update_media_widget(widget)
        for cache_key in thumb_keys:
            self.reply_thumbnails._drive_reply_thumb(cache_key)
        for host in hosts:
            self.reply_thumbnails._push_reply_images(host, visible=host._reply_thumb_visible)
        self.cache._evict_decoded_images()
        if was_at_bottom:
            self.ui.call_after_refresh(self.scroll._scroll_to_end, thread_id)
        elif thread_id in self.history_state.history_hold:
            self.ui.call_after_refresh(self.history._apply_history_hold, thread_id)
        self.ui.call_after_refresh(self._remember_media_cell_sizes)

    def _prioritize_rows(self, thread_id: str, scroll_y: int, viewport_height: int):
        def region_for(key):
            widget = self.resources._message_widgets.get(key)
            return self.layout._view_region(widget) if widget is not None else None

        wanted_entries, active_entries, extended_top, extended_bottom = prioritize(
            thread_id,
            self.conversation_state.current_messages,
            scroll_y,
            viewport_height,
            region_for,
        )
        old_active_widgets = set(self.viewport_state.media_active_widgets)
        self.viewport_state.media_wanted = {item[5] for item in wanted_entries}
        self.viewport_state.media_wanted_widgets = {item[6] for item in wanted_entries}
        self.viewport_state.media_active = {item[5] for item in active_entries}
        self.viewport_state.media_active_widgets = {item[6] for item in active_entries}
        self.viewport_state.media_wanted_clock += 1
        for cache_key in self._media_protected_keys():
            self.media_state.media_last_wanted[cache_key] = self.viewport_state.media_wanted_clock
        return active_entries, extended_top, extended_bottom, old_active_widgets

    def _prioritize_replies(self, scroll_y, viewport_height, extended_top, extended_bottom):
        # A narrowed window drops a quoted pair to one picture and a widened
        # one brings the second back, so only a width change rewrites specs.
        width = self.media_layout._media_available_width()
        if width != self.thumbnails.reply_thumb_width:
            self.thumbnails.reply_thumb_width = width
            for widget in self.resources._message_widgets.values():
                if not widget._tile_mode:
                    widget.set_reply_thumb(self.reply_thumbnails._reply_thumb_for(widget.message))
            for group in self.resources._media_groups:
                tile = group.tiles.get(group.tile_keys[0]) if group.tile_keys else None
                if tile is not None:
                    group.set_reply_thumb(self.reply_thumbnails._reply_thumb_for(tile.message))

        # Reply thumbnails want work the way rows do: same extended window,
        # same visible-first order, and the same work budget counted apart.
        viewport_bottom = scroll_y + viewport_height
        hosts = self.reply_thumbnails._reply_thumb_hosts()
        thumb_entries: list[tuple[int, float, float, int, ReplyThumbHost]] = []
        for order, host in enumerate(hosts):
            spec = host._reply_thumb
            strip = host._reply_thumb_strip
            if spec is None or strip is None or strip.parent is None:
                continue
            region = self.layout._view_region(strip)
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
            center_distance = abs(region.y + region.height / 2 - (scroll_y + viewport_height / 2))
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
        self.thumbnails.reply_thumb_active = set(thumb_keys)
        return hosts, thumb_keys

    def _prioritize_downloads(
        self, thread_id: str, active_entries, thumb_keys: list[str]
    ) -> dict[str, int]:
        # Queued but not-started work leaves with the wanted set. Remaining
        # entries are reprioritized visible-first, then by distance.
        self.downloads.media_queue[:] = [
            entry
            for entry in self.downloads.media_queue
            if entry[0] == thread_id and self._media_key_wanted(entry[2])
        ]
        priority: dict[str, int] = {}
        for index, item in enumerate(active_entries):
            priority.setdefault(item[5], index)
        for key in thumb_keys:
            priority.setdefault(key, len(priority))
        self.downloads.media_queue.sort(key=lambda entry: priority.get(entry[2], len(priority)))
        return priority
