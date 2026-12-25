from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from m_tui.media import media_cache_key
from m_tui.media_group import TILE_HEIGHT, TILE_PADDING, MediaGroup
from m_tui.media_size import SINGLE_MEDIA_MAX_HEIGHT, media_cell_box
from m_tui.models import Message
from m_tui.runtime import RuntimeResources
from m_tui.state.conversation import ConversationState
from m_tui.state.history import HistoryState
from m_tui.state.lifecycle import LifecycleState
from m_tui.state.viewport import ViewportState
from m_tui.ui.ports import TextualPorts
from m_tui.ui.widgets.conversation import ConversationView

if TYPE_CHECKING:
    from m_tui.controllers.history import HistoryController
    from m_tui.controllers.history_paint import HistoryPaintController
    from m_tui.controllers.scroll import ScrollController
    from m_tui.controllers.selection import SelectionController
    from m_tui.media_runtime.presentation import PresentationController
    from m_tui.media_runtime.size_cache import SizeCacheController
    from m_tui.media_runtime.viewport import ViewportController
    from m_tui.rendering.layout import LayoutRenderer
    from m_tui.rendering.messages import MessagesRenderer


@dataclass(kw_only=True, eq=False, repr=False)
class LayoutController:
    conversation_state: ConversationState
    history: HistoryController
    history_paint: HistoryPaintController
    history_state: HistoryState
    layout: LayoutRenderer
    lifecycle: LifecycleState
    messages: MessagesRenderer = field(init=False)
    presentation: PresentationController
    resources: RuntimeResources
    scroll: ScrollController
    selection: SelectionController
    size_cache: SizeCacheController
    ui: TextualPorts
    viewport: ViewportController
    viewport_state: ViewportState

    def _media_available_width(self) -> int:
        try:
            view = self.ui.query_one("#conversation", ConversationView)
            width = view.content_region.width or view.size.width or self.lifecycle.width or 60
        except Exception:
            width = self.lifecycle.width or 60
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
        thread_id = str(self.conversation_state.selected_id or "")
        cache_key = media_cache_key(thread_id, str(message.attachment_id))
        item_key = self._media_item_key(cache_key, widget_key)
        max_width = available if available is not None else self._media_available_width()
        if tile:
            max_width -= 2 * TILE_PADDING
        max_width = max(1, max_width)
        pixel_size = self.size_cache._media_pixel_size_for(message, cache_key, media_image)
        desired = media_cell_box(
            pixel_size,
            max_width,
            TILE_HEIGHT if tile else SINGLE_MEDIA_MAX_HEIGHT,
            tile=tile,
        )
        current = self.viewport_state.media_cell_sizes.get(item_key)
        if current is None:
            self.viewport_state.media_cell_sizes[item_key] = desired
            return desired
        if current == desired:
            return current
        return self._correct_media_box(item_key, current, desired)

    def _media_correction_blocked(self) -> bool:
        if self.selection._selection_owns_scroll() or self.lifecycle.modal_depth:
            return True
        if any(
            widget._seek_bar is not None and widget._seek_bar.dragging
            for widget in self.resources._message_widgets.values()
        ):
            return True
        if self.history_state.history_loading or self.history_state.window_extension_pending:
            return True
        player = self.resources._inline_player
        if player is not None and not player.stopped:
            return True
        audio = self.resources._audio_player
        return audio is not None and not audio.stopped and not audio.paused

    def _correct_media_box(
        self,
        item_key: tuple[str, str, str, int],
        current: tuple[int, int],
        desired: tuple[int, int],
    ) -> tuple[int, int]:
        """Apply a size correction only where it cannot move the reading row."""
        thread_id = self.conversation_state.selected_id
        widget_key = (item_key[1], item_key[2], item_key[3])
        widget = self.resources._message_widgets.get(widget_key)
        if (
            thread_id is None
            or self.conversation_state.rendered_thread_id != thread_id
            or widget is None
        ):
            self.viewport_state.media_cell_sizes[item_key] = desired
            self.viewport_state.pending_media_boxes.pop(item_key, None)
            return desired
        view = self.ui._mounted_conversation()
        if view is None:
            return current
        viewport_height = (
            view.scrollable_content_region.height or view.content_region.height or view.size.height
        )
        region = self.layout._view_region(widget)
        scroll_y = view.scroll_offset.y
        if viewport_height <= 0 or region.height <= 0:
            self.viewport_state.pending_media_boxes[item_key] = desired
            self._schedule_media_box_settle()
            return current
        if region.y >= scroll_y + viewport_height:
            # Entirely below: no visible row can move.
            self.viewport_state.media_cell_sizes[item_key] = desired
            self.viewport_state.pending_media_boxes.pop(item_key, None)
            return desired
        if region.bottom <= scroll_y and not self._media_correction_blocked():
            # Entirely above: compensate in the same gated painted frame.
            self.history_paint._mark_history_paint_pending(thread_id)
            if view.is_pinned:
                view.anchor()
            elif thread_id not in self.history_state.history_hold:
                self.history._capture_history_hold(thread_id)
            self.viewport_state.media_cell_sizes[item_key] = desired
            self.viewport_state.pending_media_boxes.pop(item_key, None)
            self.ui.call_after_refresh(self.history._apply_history_hold, thread_id)
            return desired
        # Visible, blocked, or not yet laid out: fit inside the old box now
        # and settle only after scrolling has been idle for ~0.5 seconds.
        self.viewport_state.pending_media_boxes[item_key] = desired
        self._schedule_media_box_settle()
        return current

    def _schedule_media_box_settle(self) -> None:
        if self.lifecycle.shutting_down:
            return
        if self.resources._media_box_timer is not None:
            self.resources._media_box_timer.stop()
        self.resources._media_box_timer = self.ui.set_timer(0.5, self._settle_media_boxes)

    def _settle_media_boxes(self) -> None:
        self.resources._media_box_timer = None
        if self.lifecycle.shutting_down or not self.viewport_state.pending_media_boxes:
            return
        thread_id = self.conversation_state.selected_id
        if thread_id is None or self.conversation_state.rendered_thread_id != thread_id:
            self.viewport_state.pending_media_boxes.clear()
            return
        if self._media_correction_blocked():
            self._schedule_media_box_settle()
            return
        idle_for = time.monotonic() - max(
            self.history_state.last_user_input_time,
            self.history_state.user_scroll_intent_at,
        )
        if idle_for < 0.5:
            self.resources._media_box_timer = self.ui.set_timer(
                0.5 - idle_for, self._settle_media_boxes
            )
            return
        view = self.ui._mounted_conversation()
        if view is None:
            self.viewport_state.pending_media_boxes.clear()
            return
        if view.scroll_target_y != view.scroll_y:
            self.resources._media_box_timer = self.ui.set_timer(0.1, self._settle_media_boxes)
            return

        scroll_y = view.scroll_offset.y
        needs_hold = False
        for item_key in self.viewport_state.pending_media_boxes:
            widget = self.resources._message_widgets.get((item_key[1], item_key[2], item_key[3]))
            if widget is None:
                continue
            region = self.layout._view_region(widget)
            if region.height > 0 and region.y < scroll_y + (
                view.scrollable_content_region.height or view.content_region.height
            ):
                needs_hold = True
                break
        if needs_hold:
            self.history_paint._mark_history_paint_pending(thread_id)
            if view.is_pinned:
                view.anchor()
            elif thread_id not in self.history_state.history_hold:
                self.history._capture_history_hold(thread_id)

        pending = self.viewport_state.pending_media_boxes
        self.viewport_state.pending_media_boxes = {}
        groups: set[MediaGroup] = set()
        for item_key, desired in pending.items():
            self.viewport_state.media_cell_sizes[item_key] = desired
            widget = self.resources._message_widgets.get((item_key[1], item_key[2], item_key[3]))
            if widget is None:
                continue
            parent = widget.parent
            if isinstance(parent, MediaGroup):
                groups.add(parent)
            else:
                self.presentation._update_media_widget(widget)
        for group in groups:
            self.messages._reapply_group(group)
        if needs_hold:
            if view.is_pinned:
                self.ui.call_after_refresh(self.scroll._scroll_to_end, thread_id)
            else:
                self.ui.call_after_refresh(self.history._apply_history_hold, thread_id)
        self.ui.call_after_refresh(self.viewport._schedule_media_cull)

    @staticmethod
    def _media_item_key(
        cache_key: str, widget_key: tuple[str, str, int]
    ) -> tuple[str, str, str, int]:
        """Identify one media region, including its album occurrence."""
        return (cache_key, widget_key[0], widget_key[1], widget_key[2])
