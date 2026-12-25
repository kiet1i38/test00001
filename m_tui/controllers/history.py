from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from rich.text import Text
from textual.widgets import Static

from m_tui.actions import PinDialog
from m_tui.models import HistoryResult, Message, RestoreResult
from m_tui.rendering.widget_keys import compute_widget_keys
from m_tui.runtime import RuntimeResources
from m_tui.state.conversation import ConversationState
from m_tui.state.history import HistoryState
from m_tui.state.lifecycle import LifecycleState
from m_tui.ui.ports import TextualPorts

if TYPE_CHECKING:
    from m_tui.controllers.history_paint import HistoryPaintController
    from m_tui.controllers.inbox import InboxController
    from m_tui.controllers.message_actions import MessageActionsController
    from m_tui.controllers.window_controller import WindowController
    from m_tui.media_runtime.viewport import ViewportController
    from m_tui.rendering.layout import LayoutRenderer
    from m_tui.rendering.messages import MessagesRenderer
    from m_tui.services.session import SessionController


@dataclass(kw_only=True, eq=False, repr=False)
class HistoryController:
    conversation_state: ConversationState
    history_paint: HistoryPaintController
    history_state: HistoryState
    inbox: InboxController = field(init=False)
    layout: LayoutRenderer
    lifecycle: LifecycleState
    message_actions: MessageActionsController = field(init=False)
    messages: MessagesRenderer = field(init=False)
    resources: RuntimeResources
    session: SessionController
    ui: TextualPorts
    viewport: ViewportController = field(init=False)
    window_controller: WindowController

    def _update_history_status(self) -> None:
        """Refresh the status row above the message list."""
        if not self.lifecycle.ui_ready:
            return
        status = self.ui.query_one("#history-status", Static)
        thread_id = self.conversation_state.selected_id
        force = bool(self.history_state.history_hold)
        if thread_id is None or self.conversation_state.rendered_thread_id != thread_id:
            self.inbox._update_static_text(status, Text(""), force=force)
            status.set_class(False, "-loading")
            status.set_class(False, "-error")
            return
        if thread_id in self.history_state.history_loading:
            self.inbox._update_static_text(
                status, Text("Loading older messages…", style="#5eead4"), force=force
            )
            status.set_class(True, "-loading")
            status.set_class(False, "-error")
            return
        status.set_class(False, "-loading")
        if thread_id in self.history_state.history_exhausted:
            self.inbox._update_static_text(
                status, Text("Start of conversation", style="#86aeb2"), force=force
            )
            status.set_class(False, "-error")
            return
        error = self.history_state.history_error.get(thread_id)
        if error is not None:
            self.inbox._update_static_text(
                status,
                Text(f"{error} — scroll up to retry", style="#fecdd3"),
                force=force,
            )
            status.set_class(True, "-error")
            return
        status.set_class(False, "-error")
        if not self.conversation_state.current_messages:
            self.inbox._update_static_text(
                status, Text("Scroll up to load messages", style="#86aeb2"), force=force
            )
        else:
            self.inbox._update_static_text(status, Text(""), force=force)

    def _can_load_history(self, thread_id: str) -> bool:
        """True when a history request may be started for this thread."""
        if self.lifecycle.shutting_down or self.lifecycle.modal_depth:
            return False
        if thread_id != self.conversation_state.selected_id:
            return False
        if self.conversation_state.rendered_thread_id != thread_id:
            return False
        if thread_id in self.history_state.history_loading:
            return False
        if thread_id in self.history_state.history_exhausted:
            return False
        return True

    def _trigger_history_load(self) -> None:
        """Entry point for every user-action trigger.

        Only one request per chat at a time; repeats while loading are
        ignored.  Records whether the request was made at the actual top
        (y <= 0) so a pin_required response can be deferred when the user
        is merely approaching the top.
        """
        thread_id = self.conversation_state.selected_id
        if thread_id is None:
            return
        if self.history_state.message_window.start > 0:
            self.window_controller._schedule_window_extension(thread_id)
            return
        if not self._can_load_history(thread_id):
            return
        view = self.ui._mounted_conversation()
        if view is None:
            return
        self.history_state.history_request_at_top = (
            self.history_state.message_window.start == 0 and view.scroll_offset.y <= 0
        )
        self.history_state.history_error.pop(thread_id, None)
        self.history_state.history_loading.add(thread_id)
        self.history_state.history_generation += 1
        generation = self.history_state.history_generation
        self._update_history_status()
        self.ui.run_worker(
            self._load_older_messages(thread_id, generation),
            name="m-tui-history",
            exclusive=False,
            exit_on_error=False,
        )

    def _release_history_hold(self) -> None:
        """Drop the place-hold: the user scrolled, selected, or switched."""
        thread_id = self.conversation_state.selected_id
        if thread_id is not None:
            self.history_state.history_hold.pop(thread_id, None)

    def _move_history_hold(self, delta: float) -> None:
        """Move the history hold's row offset by a user scroll delta.

        When the user scrolls by ``delta`` (positive = down), the held
        widget's row within the viewport changes by ``-delta``.  Updating
        the offset keeps the hold tracking the user's new position so a
        pending insertion can still be compensated.
        """
        thread_id = self.conversation_state.selected_id
        if thread_id is None:
            return
        hold = self.history_state.history_hold.get(thread_id)
        if hold is None:
            return
        widget_key, row_offset = hold
        self.history_state.history_hold[thread_id] = (widget_key, row_offset - delta)

    def _maybe_load_history_near_top(self) -> None:
        """Shared near-top history load trigger for all user upward movement.

        Called from the wheel handler (via _on_conversation_scroll), key
        handlers, and scrollbar-driven scrolls.  Loads older messages when
        the view is within one viewport height of the top, subject to the
        gesture rules: one request at a time, no retry after a non-success
        result without a >0.4 s pause at the actual top, and deferred
        pin_required only opening the dialog at y <= 0.
        """
        thread_id = self.conversation_state.selected_id
        if (
            thread_id is None
            or self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.conversation_state.rendered_thread_id != thread_id
        ):
            return
        view = self.ui._mounted_conversation()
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
        if self.history_state.message_window.start > 0:
            self.window_controller._schedule_window_extension(thread_id)
            return
        if not self._can_load_history(thread_id):
            return
        at_actual_top = self.history_state.message_window.start == 0 and scroll_y <= 0

        # A deferred pin_required opens the dialog at the actual top.
        # Reaching the top in the same spin is enough (no pause required);
        # this check comes before the gesture-failed gate so the deferred
        # dialog is not blocked by it.
        if self.history_state.history_pin_deferred:
            if not at_actual_top:
                return
            self.history_state.history_pin_deferred = False
            self.history_state.history_gesture_failed = False
            self.history_state.history_generation += 1
            generation = self.history_state.history_generation
            self.ui.run_worker(
                self._show_pin_dialog(thread_id, generation),
                name="m-tui-history-pin",
                exclusive=False,
                exit_on_error=False,
            )
            return

        # After a non-success result, the same continuous gesture must not
        # retry: require a >0.4 s pause since the last input AND y <= 0.
        if self.history_state.history_gesture_failed:
            now = time.monotonic()
            if now - self.history_state.last_user_input_time <= self.ui.HISTORY_KEY_THROTTLE():
                return
            if not at_actual_top:
                return
            # Retry is allowed now; clear the flag so a failure of this
            # request sets it again.
            self.history_state.history_gesture_failed = False

        self._trigger_history_load()

    def _on_history_layout_changed(self) -> None:
        """Called by ConversationView._size_updated after super().

        virtual_region reads from the compositor map, which is updated
        after the layout pass.  The apply is deferred via
        call_after_refresh so it reads current positions.
        """
        self.viewport._schedule_media_cull()
        thread_id = self.conversation_state.selected_id
        if thread_id is None or thread_id not in self.history_state.history_hold:
            return
        if self.conversation_state.rendered_thread_id != thread_id:
            return
        self.ui.call_after_refresh(self._apply_history_hold, thread_id)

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
        thread_id = self.conversation_state.selected_id
        if thread_id is None or thread_id not in self.history_state.history_hold:
            return
        if self.conversation_state.rendered_thread_id != thread_id or self.lifecycle.modal_depth:
            return
        view = self.ui._mounted_conversation()
        if view is None:
            return
        self.history_paint._mark_history_paint_pending(thread_id)
        if view.is_pinned:
            return
        new_y = max(0, view.scroll_y + delta)
        if new_y != view.scroll_y:
            self.history_state.history_scroll_adjustment = True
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
                self.history_state.history_scroll_adjustment = False

    def _capture_history_hold(self, thread_id: str) -> None:
        """Capture the top-visible widget and its row, right before render.

        Called at render time (not at request start) so scrolling during
        loading is respected: whatever is at the top when the new messages
        are rendered is what stays at the top.
        """
        view = self.ui._mounted_conversation()
        if view is None:
            return
        if view.is_pinned:
            self.history_state.history_hold.pop(thread_id, None)
            return
        scroll_y = view.scroll_offset.y
        best_key: tuple[str, str, int] | None = None
        best_y = 0
        best_offset = 0
        for key, widget in self.resources._message_widgets.items():
            region = self.layout._view_region(widget)
            if region.y + region.height <= scroll_y:
                continue
            if best_key is None or region.y < best_y:
                best_key = key
                best_y = region.y
                best_offset = region.y - scroll_y
        if best_key is not None:
            self.history_state.history_hold[thread_id] = (best_key, best_offset)
            self.history_paint._mark_history_paint_pending(thread_id)
        else:
            self.history_state.history_hold.pop(thread_id, None)

    def _apply_history_hold(self, thread_id: str) -> None:
        """Scroll so the held widget returns to its captured screen row."""
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or len(self.ui._screen_stack()) > 1
        ):
            return
        if (
            self.conversation_state.rendered_thread_id != thread_id
            or thread_id != self.conversation_state.selected_id
        ):
            return
        hold = self.history_state.history_hold.get(thread_id)
        if hold is None:
            return
        view = self.ui._mounted_conversation()
        if view is None:
            return
        if view.is_pinned:
            self.history_state.history_hold.pop(thread_id, None)
            return
        widget_key, row_offset = hold
        widget = self.resources._message_widgets.get(widget_key)
        if widget is None:
            entries = compute_widget_keys(self.conversation_state.current_messages)
            if not any(key == widget_key for _m, key, _a, _s in entries):
                # The message itself was deleted; there is no row to restore.
                self.history_state.history_hold.pop(thread_id, None)
                return
            self.messages._render_messages(
                thread_id,
                self.conversation_state.current_messages,
                preserve_scroll=True,
                force=True,
                window_ensure=widget_key,
            )
            widget = self.resources._message_widgets.get(widget_key)
            if widget is None:
                self.history_state.history_hold.pop(thread_id, None)
                return
        target_y = max(0, self.layout._view_region(widget).y - row_offset)
        current_y = view.scroll_offset.y
        if current_y != target_y:
            self.history_state.history_scroll_adjustment = True
            try:
                view.scroll_to(
                    y=target_y,
                    animate=False,
                    immediate=True,
                    release_anchor=False,
                    force=True,
                )
            finally:
                self.history_state.history_scroll_adjustment = False
            # The compositor map can lag a layout pass; keep re-applying
            # after each refresh while the scroll is still moving so the
            # hold converges once the map catches up.
            if view.scroll_offset.y != current_y:
                self.ui.call_after_refresh(self._apply_history_hold, thread_id)

    async def _load_older_messages(self, thread_id: str, generation: int) -> None:
        """Worker: call load_history, then refresh messages if loaded."""
        try:
            result: HistoryResult | None = None
            error: Exception | None = None
            try:
                async with self.session.lock:
                    if (
                        self.lifecycle.shutting_down
                        or generation != self.history_state.history_generation
                        or thread_id != self.conversation_state.selected_id
                    ):
                        return
                    await self.session._ensure_started_locked()
                    result = await self.session.backend.load_history(thread_id)
            except Exception as exc:
                error = exc

            if (
                self.lifecycle.shutting_down
                or generation != self.history_state.history_generation
                or thread_id != self.conversation_state.selected_id
            ):
                return

            if error is not None:
                self.history_state.history_error[thread_id] = "Could not load older messages"
                self.history_state.history_gesture_failed = True
                self._update_history_status()
                return

            assert result is not None
            await self._handle_history_result(thread_id, result, generation)
        finally:
            # Only clear the loading flag if this worker still owns it;
            # a newer request for the same chat may have started meanwhile.
            if generation == self.history_state.history_generation:
                self.history_state.history_loading.discard(thread_id)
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
            self.history_state.history_exhausted.add(thread_id)
            self.history_state.history_gesture_failed = True
            self._update_history_status()
            return
        if result.status == "unavailable":
            reason = result.reason or "Older messages are unavailable"
            self.history_state.history_error[thread_id] = reason
            self.history_state.history_gesture_failed = True
            self._update_history_status()
            return
        if result.status == "pin_required":
            if not self.history_state.history_request_at_top:
                # Near-top (y > 0): do not interrupt; remember and open
                # the dialog only on a new request at the actual top.
                self.history_state.history_pin_deferred = True
                self.history_state.history_gesture_failed = True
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
            self.history_state.history_error[thread_id] = "No new messages yet"
            self.history_state.history_gesture_failed = True
            self._update_history_status()
            return
        # Success with added > 0: the same spin may load the next page.
        self.history_state.history_gesture_failed = False
        self.history_state.history_pin_deferred = False
        # Fetch the updated message list and re-render with place kept.
        await self._refresh_after_history(thread_id, generation)

    async def _refresh_after_history(self, thread_id: str, generation: int) -> None:
        """Re-fetch messages after history loaded and re-render in place."""
        messages: list[Message] | None = None
        error: Exception | None = None
        try:
            async with self.session.lock:
                if (
                    self.lifecycle.shutting_down
                    or generation != self.history_state.history_generation
                    or thread_id != self.conversation_state.selected_id
                ):
                    return
                messages = await self.session.backend.messages(thread_id)
        except Exception as exc:
            error = exc

        if (
            self.lifecycle.shutting_down
            or generation != self.history_state.history_generation
            or thread_id != self.conversation_state.selected_id
        ):
            return
        if error is not None:
            self.history_state.history_error[thread_id] = "Could not refresh messages"
            self.history_state.history_gesture_failed = True
            self._update_history_status()
            return
        self.history_state.history_error.pop(thread_id, None)
        # Capture the hold NOW (at render time), so scrolling during the
        # load is respected, then render and apply the hold after layout.
        self._capture_history_hold(thread_id)
        new_messages = list(messages or [])
        self.messages._render_messages(
            thread_id,
            new_messages,
            preserve_scroll=True,
            window_grow=len(new_messages),
        )
        self.ui.call_after_refresh(self._apply_history_hold, thread_id)
        self._update_history_status()

    async def _show_pin_dialog(self, thread_id: str, generation: int) -> None:
        """Show the PIN dialog; on success continue the history request once."""
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or thread_id != self.conversation_state.selected_id
        ):
            return

        async def on_submit(pin: str) -> RestoreResult:
            # The PIN exists only in this call frame; never log or store it.
            try:
                async with self.session.lock:
                    if self.lifecycle.shutting_down:
                        return RestoreResult(
                            status="unavailable",
                            reason="The app is shutting down.",
                        )
                    await self.session._ensure_started_locked()
                    result = await self.session.backend.restore_history(pin)
                    return result
            except Exception:
                return RestoreResult(
                    status="unavailable",
                    reason="It is unknown whether the attempt counted; check Messenger before retrying.",
                )
            finally:
                pin = ""

        await self.message_actions._push_modal(
            PinDialog(on_submit),
            thread_id,
            lambda success: self._pin_dialog_closed(thread_id, generation, success),
        )

    async def _pin_dialog_closed(self, thread_id: str, generation: int, result: str | None) -> None:
        """After the PIN dialog closes, continue history once on success."""
        if result != "success":
            # Cancelled or failed: the same gesture must not retry.
            self.history_state.history_gesture_failed = True
            self._update_history_status()
            return
        if (
            self.lifecycle.shutting_down
            or generation != self.history_state.history_generation
            or thread_id != self.conversation_state.selected_id
        ):
            return
        # Restore succeeded: continue the original history request once.
        self.history_state.history_loading.add(thread_id)
        self.history_state.history_generation += 1
        generation = self.history_state.history_generation
        self._update_history_status()
        self.ui.run_worker(
            self._load_older_messages(thread_id, generation),
            name="m-tui-history",
            exclusive=False,
            exit_on_error=False,
        )

    async def _handle_restore_pending(self, thread_id: str, generation: int) -> None:
        """history returned restore_pending: call restore without a PIN once."""
        self.history_state.history_loading.add(thread_id)
        self._update_history_status()
        status = self.ui.query_one("#history-status", Static)
        self.inbox._update_static_text(status, Text("Finishing setup…", style="#5eead4"))
        try:
            result: RestoreResult | None = None
            error: Exception | None = None
            try:
                async with self.session.lock:
                    if (
                        self.lifecycle.shutting_down
                        or generation != self.history_state.history_generation
                        or thread_id != self.conversation_state.selected_id
                    ):
                        return
                    await self.session._ensure_started_locked()
                    result = await self.session.backend.restore_history()
            except Exception as exc:
                error = exc

            if (
                self.lifecycle.shutting_down
                or generation != self.history_state.history_generation
                or thread_id != self.conversation_state.selected_id
            ):
                return

            if error is not None:
                self.history_state.history_error[thread_id] = "Setup could not be finished"
                self.history_state.history_gesture_failed = True
                self._update_history_status()
                return

            assert result is not None
            if result.status in {"done", "already_done"}:
                # Continue the history request once.
                self.history_state.history_generation += 1
                new_generation = self.history_state.history_generation
                self.ui.run_worker(
                    self._load_older_messages(thread_id, new_generation),
                    name="m-tui-history",
                    exclusive=False,
                    exit_on_error=False,
                )
                return
            reason = result.reason or "Setup could not be finished"
            self.history_state.history_error[thread_id] = reason
            self.history_state.history_gesture_failed = True
            self._update_history_status()
        finally:
            if generation == self.history_state.history_generation:
                self.history_state.history_loading.discard(thread_id)
                self._update_history_status()
