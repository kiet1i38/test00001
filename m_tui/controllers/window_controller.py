from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from m_tui.runtime import RuntimeResources
from m_tui.state.composer import ComposerState
from m_tui.state.conversation import ConversationState
from m_tui.state.history import HistoryState
from m_tui.state.lifecycle import LifecycleState
from m_tui.ui.ports import TextualPorts

if TYPE_CHECKING:
    from m_tui.controllers.history import HistoryController
    from m_tui.controllers.selection import SelectionController
    from m_tui.rendering.messages import MessagesRenderer


MESSAGE_WINDOW_GROW = 40


@dataclass(kw_only=True, eq=False, repr=False)
class WindowController:
    composer_state: ComposerState
    conversation_state: ConversationState
    history: HistoryController = field(init=False)
    history_state: HistoryState
    lifecycle: LifecycleState
    messages: MessagesRenderer = field(init=False)
    resources: RuntimeResources
    selection: SelectionController = field(init=False)
    ui: TextualPorts

    def _cancel_window_trim(self) -> None:
        self.history_state.window_trim_token += 1
        if self.resources._window_trim_timer is not None:
            self.resources._window_trim_timer.stop()
            self.resources._window_trim_timer = None

    def _schedule_window_trim(self, thread_id: str) -> None:
        """Arm one idle trim when the mounted suffix is oversized."""
        self._cancel_window_trim()
        if (
            self.lifecycle.shutting_down
            or self.conversation_state.selected_id != thread_id
            or self.conversation_state.rendered_thread_id != thread_id
            or self.history_state.message_window.end - self.history_state.message_window.start
            <= self.ui.MESSAGE_WINDOW_TRIM_THRESHOLD()
        ):
            return
        self.history_state.window_trim_token += 1
        token = self.history_state.window_trim_token
        self.resources._window_trim_timer = self.ui.set_timer(
            self.ui.MESSAGE_WINDOW_IDLE_SECONDS(),
            lambda: self._trim_message_window_if_idle(thread_id, token),
        )

    def _trim_message_window_if_idle(self, thread_id: str, token: int) -> None:
        """Trim at the true bottom without disturbing active reading or work."""
        if token != self.history_state.window_trim_token:
            return
        self.resources._window_trim_timer = None
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.conversation_state.selected_id != thread_id
            or self.conversation_state.rendered_thread_id != thread_id
            or self.selection._selection_owns_scroll()
            or self.history_state.window_extension_pending
            or self.conversation_state.loading_messages
            or self.lifecycle.refreshing
            or self.lifecycle.auto_refresh_running
            or self.composer_state.sending
            or self.composer_state.transferring
            or bool(self.history_state.history_loading)
        ):
            return
        player = self.resources._inline_player
        if player is not None and not player.stopped:
            return
        audio = self.resources._audio_player
        if audio is not None and not audio.stopped:
            return
        if (
            time.monotonic()
            - max(
                self.history_state.last_user_input_time,
                self.history_state.user_scroll_intent_at,
            )
            < self.ui.MESSAGE_WINDOW_IDLE_SECONDS()
        ):
            return
        view = self.ui._mounted_conversation()
        if view is None:
            return
        if not (view.is_pinned or view.scroll_offset.y >= view.max_scroll_y):
            return
        if (
            self.history_state.message_window.end - self.history_state.message_window.start
            <= self.ui.MESSAGE_WINDOW_TRIM_THRESHOLD()
        ):
            return
        # Anchoring keeps the newest row fixed while older rows disappear.
        view.anchor()
        self.messages._render_messages(
            thread_id,
            self.conversation_state.current_messages,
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
        if ensure is None and self.history_state.message_window.start <= 0:
            return False
        if self.history_state.window_extension_pending:
            return True
        self.history_state.window_extension_pending = True
        self.history_state.window_extension_token += 1
        token = self.history_state.window_extension_token
        self.ui.call_after_refresh(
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
        if token != self.history_state.window_extension_token:
            return
        self.history_state.window_extension_pending = False
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.conversation_state.selected_id != thread_id
            or self.conversation_state.rendered_thread_id != thread_id
        ):
            return
        if ensure is None and self.history_state.message_window.start <= 0:
            return
        if ensure is not None and ensure in self.resources._message_widgets:
            return
        before = self.history_state.message_window.start
        self.history._capture_history_hold(thread_id)
        self.messages._render_messages(
            thread_id,
            self.conversation_state.current_messages,
            preserve_scroll=True,
            force=True,
            window_grow=amount,
            window_ensure=ensure,
        )
        if self.history_state.message_window.start != before or ensure is not None:
            self.ui.call_after_refresh(self.history._apply_history_hold, thread_id)
