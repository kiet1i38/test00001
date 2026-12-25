from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from m_tui.runtime import RuntimeResources
from m_tui.state.conversation import ConversationState
from m_tui.state.history import HistoryState
from m_tui.state.lifecycle import LifecycleState
from m_tui.ui.ports import TextualPorts

if TYPE_CHECKING:
    from m_tui.controllers.history import HistoryController
    from m_tui.rendering.layout import LayoutRenderer


@dataclass(kw_only=True, eq=False, repr=False)
class HistoryPaintController:
    conversation_state: ConversationState
    history: HistoryController = field(init=False)
    history_state: HistoryState
    layout: LayoutRenderer
    lifecycle: LifecycleState
    resources: RuntimeResources
    ui: TextualPorts

    def _history_paint_bypass(self, screen, thread_id: str | None) -> bool:
        """True when gating could hide a modal, another thread, or old screen."""
        stack = self.ui._screen_stack()
        if self.lifecycle.modal_depth or len(stack) > 1 or not stack or screen is not stack[-1]:
            return True
        return any(
            pending != thread_id or pending != self.conversation_state.rendered_thread_id
            for pending in self.history_state.history_paint_pending
        )

    def _history_paint_consistent(self, thread_id: str) -> bool:
        view = self.ui._mounted_conversation()
        if view is None:
            return True
        if view.is_pinned:
            if view.scroll_offset.y < view.max_scroll_y:
                return False
            keys = self.history_state.message_window.keys
            if not keys:
                return True
            widget = self.resources._message_widgets.get(keys[-1])
            if widget is None:
                return False
            viewport = view.scrollable_content_region
            return widget.region.bottom <= viewport.bottom + 1
        hold = self.history_state.history_hold.get(thread_id)
        if hold is None:
            return True
        widget_key, row_offset = hold
        widget = self.resources._message_widgets.get(widget_key)
        if widget is None:
            return False
        expected = view.scrollable_content_region.y + row_offset
        return abs(widget.region.y - expected) <= 1

    def _history_paint_hold_unreachable(self, thread_id: str) -> bool:
        hold = self.history_state.history_hold.get(thread_id)
        if hold is None:
            return False
        widget_key, row_offset = hold
        widget = self.resources._message_widgets.get(widget_key)
        if widget is None:
            return True
        view = self.ui._mounted_conversation()
        if view is None:
            return True
        target_y = self.layout._view_region(widget).y - row_offset
        return target_y < 0 or target_y > view.max_scroll_y

    def _mark_history_paint_pending(self, thread_id: str) -> None:
        if self.lifecycle.shutting_down or self.history_state.history_paint_releasing:
            return
        if thread_id not in self.history_state.history_paint_pending:
            self.history_state.history_paint_pending.add(thread_id)
            self.history_state.history_paint_withheld[thread_id] = 0
            self.history_state.history_paint_started[thread_id] = time.monotonic()
        self._schedule_gated_history_paint(thread_id)

    def _schedule_gated_history_paint(self, thread_id: str) -> None:
        if (
            thread_id not in self.history_state.history_paint_pending
            or self.lifecycle.shutting_down
        ):
            return
        if thread_id not in self.history_state.history_paint_scheduled:
            self.history_state.history_paint_scheduled.add(thread_id)
            self.ui.call_after_refresh(self._continue_gated_history_paint, thread_id)
        if thread_id not in self.resources._history_paint_timers:
            self.resources._history_paint_timers[thread_id] = self.ui.set_timer(
                self.ui.HISTORY_PAINT_MAX_SECONDS(),
                lambda: self._expire_gated_history_paint(thread_id),
            )

    def _continue_gated_history_paint(self, thread_id: str) -> None:
        self.history_state.history_paint_scheduled.discard(thread_id)
        if (
            thread_id not in self.history_state.history_paint_pending
            or self.lifecycle.shutting_down
        ):
            return
        if self.ui._mounted_conversation() is None:
            self._clear_history_paint_state()
            return
        stack = self.ui._screen_stack()
        screen = stack[-1] if stack else None
        started = self.history_state.history_paint_started.get(thread_id, time.monotonic())
        if (
            self._history_paint_bypass(screen, thread_id)
            or self._history_paint_consistent(thread_id)
            or self._history_paint_hold_unreachable(thread_id)
        ):
            self._release_history_paints()
            return
        if time.monotonic() - started >= self.ui.HISTORY_PAINT_MAX_SECONDS():
            self._release_history_paints(refresh=True)
            return
        self.history._apply_history_hold(thread_id)
        view = self.ui._mounted_conversation()
        if thread_id in self.history_state.history_paint_pending and view is not None:
            view.refresh(layout=True)

    def _expire_gated_history_paint(self, thread_id: str) -> None:
        if self.lifecycle.shutting_down:
            return
        if thread_id in self.history_state.history_paint_pending:
            self._release_history_paints(refresh=True)

    def _clear_history_paint_state(self) -> None:
        pending = tuple(self.history_state.history_paint_pending)
        for timer in self.resources._history_paint_timers.values():
            timer.stop()
        self.resources._history_paint_timers.clear()
        self.history_state.history_paint_pending.clear()
        self.history_state.history_paint_scheduled.clear()
        self.history_state.history_paint_withheld.clear()
        self.history_state.history_paint_started.clear()
        if not self.lifecycle.shutting_down:
            for pending_thread in pending:
                hold = self.history_state.history_hold.get(pending_thread)
                if hold is not None and hold[0] not in self.resources._message_widgets:
                    # A window trim may have unmounted the row. Recreate it if
                    # it still exists; _apply_history_hold drops deleted rows.
                    self.ui.call_after_refresh(self.history._apply_history_hold, pending_thread)

    def _open_history_paint(self, screen, renderable) -> None:
        """Open without a full repaint when no update was actually withheld."""
        if any(self.history_state.history_paint_withheld.values()):
            self._release_history_paints()
            return
        self._clear_history_paint_state()
        self.ui.display(screen, renderable)

    def _release_history_paints(self, *, refresh: bool = False) -> None:
        """Subsume every withheld delta in one current full-screen repaint."""
        if not self.history_state.history_paint_pending:
            return
        self._clear_history_paint_state()
        if self.lifecycle.shutting_down:
            return
        if not self.ui._screen_stack():
            return
        screen = self.ui._screen_stack()[-1]
        self.history_state.history_paint_releasing = True
        try:
            if refresh:
                # A virtual-size watcher can shift scroll_y after the map was
                # arranged. At the hard bound we cannot wait for another delta,
                # so arrange once more and suppress its recursive display.
                self.history_state.history_paint_suppress = True
                try:
                    screen._refresh_layout(scroll=True)
                finally:
                    self.history_state.history_paint_suppress = False
            update = screen._compositor.render_update(
                full=True, screen_stack=self.ui._background_screens()
            )
            # Dispatch through self._display so test drivers and hooks see the
            # same full update that reaches the terminal.
            self.ui._display(screen, update)
        finally:
            self.history_state.history_paint_suppress = False
            self.history_state.history_paint_releasing = False
