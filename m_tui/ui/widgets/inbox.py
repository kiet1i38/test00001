from __future__ import annotations

from rich.text import Text
from textual.widgets import ListItem, ListView

from m_tui.attachment_rows import preview_text
from m_tui.models import Conversation


class InboxListView(ListView):
    """ListView whose positional index can be changed without emitting events."""

    _highlight_suspensions = 0

    def watch_index(self, old_index: int | None, new_index: int | None) -> None:
        if self._highlight_suspensions:
            return
        super().watch_index(old_index, new_index)


class ConversationItem(ListItem):
    """One inbox row which draws its title and preview itself."""

    def __init__(self, conversation: Conversation) -> None:
        self.conversation_id = str(conversation.id)
        self._title = str(conversation.title)
        self._preview = preview_text(str(conversation.preview))
        super().__init__(markup=False)

    @property
    def title_text(self) -> str:
        return self._title

    @property
    def preview_text(self) -> str:
        return self._preview

    def update_conversation(self, conversation: Conversation) -> bool:
        """Update changed text without replacing the row or requesting layout."""
        conversation_id = str(conversation.id)
        title = str(conversation.title)
        preview = preview_text(str(conversation.preview))
        if (
            conversation_id == self.conversation_id
            and title == self._title
            and preview == self._preview
        ):
            return False
        self.conversation_id = conversation_id
        self._title = title
        self._preview = preview
        self.refresh(layout=False)
        return True

    def render(self) -> Text:
        text = Text(end="", no_wrap=True, overflow="ellipsis")
        text.append(self._title, style="bold")
        text.append("\n")
        text.append(self._preview, style="#86aeb2")
        return text
