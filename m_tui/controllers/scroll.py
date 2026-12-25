from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from textual.geometry import Offset, Region

from m_tui import gc_tune
from m_tui.media_group import MediaGroup, compute_media_groups
from m_tui.rendering.widget_keys import compute_widget_keys
from m_tui.runtime import RuntimeResources
from m_tui.state.conversation import ConversationState
from m_tui.state.history import HistoryState
from m_tui.state.lifecycle import LifecycleState
from m_tui.ui.ports import TextualPorts
from m_tui.ui.widgets.conversation import ConversationView

if TYPE_CHECKING:
    from m_tui.controllers.history import HistoryController
    from m_tui.controllers.new_messages import NewMessagesController
    from m_tui.controllers.selection import SelectionController
    from m_tui.controllers.window_controller import WindowController
    from m_tui.media_runtime.viewport import ViewportController
    from m_tui.rendering.layout import LayoutRenderer
    from m_tui.rendering.messages import MessagesRenderer


@dataclass(kw_only=True, eq=False, repr=False)
class ScrollController:
    conversation_state: ConversationState
    history: HistoryController
    history_state: HistoryState
    layout: LayoutRenderer
    lifecycle: LifecycleState
    messages: MessagesRenderer = field(init=False)
    new_messages: NewMessagesController = field(init=False)
    resources: RuntimeResources
    selection: SelectionController
    ui: TextualPorts
    viewport: ViewportController = field(init=False)
    window_controller: WindowController

    def _scroll_to_message(self, message_id: str) -> None:
        """Scroll the selected tile (or first part) into view.

        The target is computed from ``_view_region`` (content coordinates)
        rather than ``widget.scroll_visible``: tiles live inside a
        MediaGroup, whose parent-relative ``virtual_region`` makes
        scroll_visible land one row off.  Any history hold is released so
        culling cannot undo the selection scroll.
        """
        view = self.ui.query_one("#conversation", ConversationView)
        view.release_anchor()
        self.history._release_history_hold()
        entries = compute_widget_keys(self.conversation_state.current_messages)
        units = compute_media_groups(entries)
        selected = self.selection._selected_entry(entries, units)
        widget = None
        if selected is not None:
            widget = self.resources._message_widgets.get(entries[selected[1]][1])
        if (
            widget is None
            and selected is not None
            and self.conversation_state.selected_id is not None
        ):
            self.messages._render_messages(
                self.conversation_state.selected_id,
                self.conversation_state.current_messages,
                preserve_scroll=True,
                force=True,
                window_ensure=entries[selected[1]][1],
            )
            widget = self.resources._message_widgets.get(entries[selected[1]][1])
        if widget is None:
            # Fallback: first widget with this message id.
            for (key_id, _aid, _occ), candidate in self.resources._message_widgets.items():
                if key_id == message_id:
                    widget = candidate
                    break
        if widget is not None:
            self.ui.call_after_refresh(self._scroll_widget_into_view, widget)

    def _scroll_widget_into_view(self, widget) -> None:
        """Scroll ``widget`` fully into view using content coordinates.

        A tile in the first row of a group also brings the group's sender
        line into view when the union fits the viewport.  An item taller
        than the view aligns to its top.
        """
        if self.lifecycle.shutting_down or self.lifecycle.modal_depth:
            return
        view = self.ui._mounted_conversation()
        if view is None:
            return
        region = self.layout._view_region(widget)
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
                first_row_y = min(self.layout._view_region(t).y for t in tiles)
                if region.y <= first_row_y:
                    top = self.layout._view_region(group).y
                    if region.bottom - top <= viewport:
                        region = Region(region.x, top, region.width, region.bottom - top)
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
            y=target,
            animate=False,
            immediate=True,
            release_anchor=False,
            force=True,
        )

    def _scroll_to_end(self, thread_id: str) -> None:
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.conversation_state.rendered_thread_id != thread_id
        ):
            return
        view = self.ui._mounted_conversation()
        if view is None:
            return
        # Anchoring keeps the newest message in view while pictures load and grow.
        view.anchor()
        if self.conversation_state.selected_id == thread_id:
            self.window_controller._schedule_window_trim(thread_id)

    def _restore_message_scroll(self, thread_id: str, offset: Offset) -> None:
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.conversation_state.rendered_thread_id != thread_id
        ):
            return
        if self.selection._selection_owns_scroll():
            # The offset was captured before the selection scroll ran;
            # restoring it would undo that scroll (scroll_to defers the
            # actual move by another refresh when immediate is False).
            return
        view = self.ui._mounted_conversation()
        if view is None:
            return
        view.scroll_to(
            x=offset.x,
            y=offset.y,
            animate=False,
        )

    def _mark_user_scroll_intent(self, *, check_selection: bool = True) -> None:
        """Mark that the user initiated a scroll (wheel/key/scrollbar).

        Sets both the gesture-tracking timestamp (for the 0.4 s retry gap)
        and the scroll-intent timestamp (for the ~1 s user-caused window).
        """
        now = time.monotonic()
        self.history_state.last_user_input_time = now
        self.history_state.user_scroll_intent_at = now
        view = self.ui._mounted_conversation()
        if view is not None:
            view._clear_selection_after_scroll = check_selection
        self.window_controller._cancel_window_trim()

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
        self.viewport._schedule_media_cull()
        delta = new_y - old_y
        if delta == 0:
            return
        self.window_controller._cancel_window_trim()
        # Move the history hold by the user's scroll delta rather than
        # dropping it.  Only for user-caused scrolls; programmatic
        # adjustments (_history_scroll_adjustment) don't move the hold.
        if not self.history_state.history_scroll_adjustment:
            self.history._move_history_hold(delta)
        # Only upward movement can trigger a history load.
        if delta >= 0:
            thread_id = self.conversation_state.selected_id
            view = self.ui._mounted_conversation()
            if view is None:
                return
            if view.is_pinned or new_y >= view.max_scroll_y:
                self.new_messages._clear_new_messages()
            if (
                delta > 0
                and thread_id is not None
                and (view.is_pinned or new_y >= view.max_scroll_y)
            ):
                self.window_controller._schedule_window_trim(thread_id)
            return
        # History-hold adjustments are programmatic; never load from them.
        if self.history_state.history_scroll_adjustment:
            return
        # Only scrolls caused by a fresh user intent count.  This is a
        # positive signal: wheel, key, and scrollbar handlers mark intent;
        # programmatic scrolls (opening, clamping, photo resize) don't.
        if time.monotonic() - self.history_state.user_scroll_intent_at > 1.0:
            return
        self.history._maybe_load_history_near_top()
