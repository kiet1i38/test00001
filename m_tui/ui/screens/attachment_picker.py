from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Label, ListItem, ListView, Static

from m_tui.media_group import _is_generated_caption
from m_tui.models import Message
from m_tui.rendering.labels import _kind_label


class AttachmentItem(ListItem):
    """One attachment in the keyboard-accessible save picker."""

    def __init__(self, message: Message, position: int) -> None:
        kind = message.attachment_kind or "file"
        text = str(message.text)
        if _is_generated_caption(text, kind):
            text = _kind_label(kind)
        label = Text(f"{position}. {message.sender}: {text}")
        super().__init__(Label(label))
        self.attachment_id = str(message.attachment_id)


class AttachmentPicker(ModalScreen[str | None]):
    """Choose one of the current thread's attachments with the keyboard."""

    CSS = """
    AttachmentPicker { align: center middle; background: #071418 80%; }
    AttachmentPicker #attachment-dialog {
        width: 72; max-width: 100%; height: auto; max-height: 100%;
        padding: 1 1 0 1; background: #0b2227; border: round #28545a;
    }
    AttachmentPicker #attachment-title {
        height: 1; color: #5eead4; text-style: bold;
        overflow: hidden; text-overflow: ellipsis;
    }
    AttachmentPicker #attachment-list {
        height: auto; max-height: 16; margin-top: 1;
        background: #071418; border: round #28545a;
    }
    AttachmentPicker #attachment-list:focus { border: round #5eead4; }
    AttachmentPicker AttachmentItem {
        height: auto; min-height: 1; padding: 0 1;
        background: #0d2026; color: #d7e6e8;
    }
    AttachmentPicker AttachmentItem.-highlight { background: #17494d; color: #ffffff; }
    AttachmentPicker #attachment-help {
        height: 1; margin-top: 1; color: #86aeb2;
        overflow: hidden; text-overflow: ellipsis;
    }
    """

    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]

    def __init__(self, messages: list[Message], title: str) -> None:
        super().__init__()
        self._attachments = [m for m in messages if m.attachment_id]
        self._title = str(title)

    def compose(self) -> ComposeResult:
        with Vertical(id="attachment-dialog"):
            yield Static(
                Text(f"Save attachment | {self._title}", style="bold #5eead4"),
                id="attachment-title",
                markup=False,
            )
            yield ListView(
                *(AttachmentItem(m, p) for p, m in enumerate(self._attachments, start=1)),
                id="attachment-list",
            )
            yield Static(
                Text("Up/Down choose | Enter select | Esc cancel"),
                id="attachment-help",
                markup=False,
            )

    def on_mount(self) -> None:
        attachments = self.query_one("#attachment-list", ListView)
        attachments.index = 0 if self._attachments else None
        attachments.focus()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if event.list_view.id != "attachment-list":
            return
        event.stop()
        if isinstance(event.item, AttachmentItem):
            self.dismiss(event.item.attachment_id)

    def action_cancel(self) -> None:
        self.dismiss(None)
