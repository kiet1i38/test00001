from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from textual.css.query import NoMatches

from m_tui.models import Message
from m_tui.rendering.widget_keys import compute_widget_keys
from m_tui.state.conversation import ConversationState
from m_tui.state.history import HistoryState
from m_tui.state.lifecycle import LifecycleState
from m_tui.state.selection import SelectionState
from m_tui.ui.ports import TextualPorts
from m_tui.ui.widgets.conversation import ConversationView
from m_tui.ui.widgets.new_messages import NewMessagesButton

if TYPE_CHECKING:
    from m_tui.controllers.history import HistoryController
    from m_tui.controllers.scroll import ScrollController
    from m_tui.controllers.selection import SelectionController
    from m_tui.rendering.messages import MessagesRenderer
    from m_tui.ui.status import StatusController


@dataclass(kw_only=True, eq=False, repr=False)
class NewMessagesController:
    conversation_state: ConversationState
    history: HistoryController
    history_state: HistoryState
    lifecycle: LifecycleState
    messages: MessagesRenderer = field(init=False)
    scroll: ScrollController
    selection: SelectionController
    selection_state: SelectionState
    status: StatusController = field(init=False)
    ui: TextualPorts

    def _pending_new_message_count(self) -> int:
        if self.conversation_state.selected_id is None:
            return 0
        return len(
            self.conversation_state.new_message_ids.get(self.conversation_state.selected_id, ())
        )

    def _reading_at_bottom(self, view: ConversationView) -> bool:
        return view.is_pinned or view.scroll_offset.y >= view.max_scroll_y

    def _note_new_messages(self, thread_id: str, messages: list[Message]) -> None:
        if self.lifecycle.shutting_down or self.lifecycle.modal_depth:
            return
        if (
            self.conversation_state.rendered_thread_id != thread_id
            or self.conversation_state.selected_id != thread_id
        ):
            return
        previous = self.conversation_state.current_messages
        if not previous or not messages:
            return
        view = self.ui._mounted_conversation()
        if view is None:
            return
        if self._reading_at_bottom(view):
            if self.conversation_state.new_message_ids:
                self.conversation_state.new_message_ids.clear()
            return
        known = {message.id for message in previous if message.id}
        if not any(message.id in known for message in messages):
            return
        tail_start = 0
        for index, message in enumerate(messages):
            if message.id in known:
                tail_start = index + 1
        pending = self.conversation_state.new_message_ids.setdefault(thread_id, [])
        for message in messages[tail_start:]:
            if len(pending) >= self.ui.NEW_MESSAGE_ID_LIMIT():
                return
            if not message.id or message.from_me:
                continue
            if message.id in known or message.id in pending:
                continue
            pending.append(message.id)

    def _sync_new_messages_button(self) -> None:
        if not self.lifecycle.ui_ready or self.lifecycle.shutting_down:
            return
        try:
            button = self.ui.query_one("#new-messages", NewMessagesButton)
        except NoMatches:
            return
        count = self._pending_new_message_count()
        if count == button.count:
            return
        button.set_count(count)
        self.status._update_shortcuts()

    def _clear_new_messages(self) -> None:
        if not self.conversation_state.new_message_ids:
            return
        self.conversation_state.new_message_ids.clear()
        self._sync_new_messages_button()

    def _ensure_newest_message(self, thread_id: str) -> None:
        if (
            self.conversation_state.rendered_thread_id != thread_id
            or not self.conversation_state.current_messages
        ):
            return
        entries = compute_widget_keys(self.conversation_state.current_messages)
        if not entries:
            return
        if self.history_state.message_window.end >= len(entries):
            return
        self.messages._render_messages(
            thread_id,
            self.conversation_state.current_messages,
            preserve_scroll=True,
            force=True,
            window_ensure=entries[-1][1],
        )

    def _jump_to_latest(self) -> None:
        thread_id = self.conversation_state.selected_id
        if thread_id is None or self.lifecycle.shutting_down or self.lifecycle.modal_depth:
            return
        self._clear_new_messages()
        self.history._release_history_hold()
        if self.ui._mounted_conversation() is None:
            return
        newest = (
            self.conversation_state.current_messages[-1].id
            if self.conversation_state.current_messages
            else None
        )
        if (
            self.selection._selection_owns_scroll()
            and self.selection_state.message_cursor_id != newest
        ):
            previous = self.selection_state.message_cursor_id
            self.selection._clear_message_selection()
            self.messages._refresh_selection_render(previous)
        self._ensure_newest_message(thread_id)
        self.scroll._scroll_to_end(thread_id)
        self.ui.call_after_refresh(self.scroll._scroll_to_end, thread_id)

    def action_latest(self) -> None:
        """Ctrl+End reaches the newest message from anywhere in the chat."""
        self._jump_to_latest()
