"""Responsive Textual messenger interface."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.geometry import Offset
from textual.screen import ModalScreen
from textual.timer import Timer
from textual.widgets import Input, Label, ListItem, ListView, RichLog, Static

from .actions import ConfirmUnsendDialog, EmojiPicker, TransferDialog
from .models import Backend, Conversation, Message, ReplyTo


class ConversationItem(ListItem):
    """An inbox row that keeps its thread id out of the DOM id."""

    def __init__(self, conversation: Conversation) -> None:
        title_text = str(conversation.title)
        if conversation.encrypted:
            title_text += " [ENCRYPTED]"
        title = Text(title_text, style="bold")
        preview = Text(str(conversation.preview), style="#86aeb2")
        super().__init__(
            Vertical(
                Label(title),
                Label(preview),
            )
        )
        self.conversation_id = str(conversation.id)


class ConversationLog(RichLog):
    """A focusable, scrollable message log with ID-based selection."""

    can_focus = True

    async def _on_key(self, event: events.Key) -> None:
        handler = getattr(self.app, "_handle_message_log_key", None)
        if handler is not None:
            await handler(event)


class ComposerInput(Input):
    """Single-line composer which enters message selection on Up."""

    async def _on_key(self, event: events.Key) -> None:
        if event.key == "up":
            handler = getattr(self.app, "_handle_composer_up", None)
            if handler is not None and handler(event):
                return
        await super()._on_key(event)


class AttachmentItem(ListItem):
    """One attachment in the keyboard-accessible save picker."""

    def __init__(self, message: Message, position: int) -> None:
        label = Text(f"{position}. {message.sender}: {message.text}")
        label.append(f" [{message.attachment_id}]", style="#86aeb2")
        super().__init__(Label(label))
        self.attachment_id = str(message.attachment_id)


class AttachmentPicker(ModalScreen[str | None]):
    """Choose one of the current thread's attachments with the keyboard."""

    CSS = """
    AttachmentPicker {
        align: center middle;
        background: #071418 80%;
    }

    AttachmentPicker #attachment-dialog {
        width: 72;
        max-width: 100%;
        height: auto;
        max-height: 100%;
        padding: 1 1 0 1;
        background: #0b2227;
        border: round #28545a;
    }

    AttachmentPicker #attachment-title {
        height: 1;
        color: #5eead4;
        text-style: bold;
        overflow: hidden;
        text-overflow: ellipsis;
    }

    AttachmentPicker #attachment-list {
        height: auto;
        max-height: 16;
        margin-top: 1;
        background: #071418;
        border: round #28545a;
    }

    AttachmentPicker #attachment-list:focus {
        border: round #5eead4;
    }

    AttachmentPicker AttachmentItem {
        height: auto;
        min-height: 1;
        padding: 0 1;
        background: #0d2026;
        color: #d7e6e8;
    }

    AttachmentPicker AttachmentItem.-highlight {
        background: #17494d;
        color: #ffffff;
    }

    AttachmentPicker #attachment-help {
        height: 1;
        margin-top: 1;
        color: #86aeb2;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    def __init__(self, messages: list[Message], title: str) -> None:
        super().__init__()
        self._attachments = [
            message for message in messages if message.attachment_id
        ]
        self._title = str(title)

    def compose(self) -> ComposeResult:
        with Vertical(id="attachment-dialog"):
            yield Static(
                Text(f"Save attachment | {self._title}", style="bold #5eead4"),
                id="attachment-title",
                markup=False,
            )
            yield ListView(
                *(
                    AttachmentItem(message, position)
                    for position, message in enumerate(self._attachments, start=1)
                ),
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


class MessengerApp(App[None]):
    """A two-pane messenger that explicitly opens chats before reading them."""

    TITLE = "M/TUI"
    SUB_TITLE = "Dark ink messenger"
    AUTO_REFRESH_SECONDS = 3.0
    NARROW_WIDTH = 76

    CSS = """
    Screen {
        background: #071418;
        color: #d7e6e8;
    }

    #header {
        height: 3;
        padding: 0 1;
        background: #0b2227;
        border-bottom: tall #1d4a4f;
    }

    #brand {
        width: auto;
        height: 3;
        padding: 1 2 0 0;
        color: #5eead4;
        text-style: bold;
        background: #0b2227;
    }

    #header-context {
        width: 1fr;
        height: 3;
        padding: 1 0 0 1;
        color: #86aeb2;
        background: #0b2227;
    }

    #panes {
        height: 1fr;
        min-height: 0;
    }

    #inbox-pane {
        width: 36;
        min-width: 25;
        max-width: 46;
        height: 1fr;
        border-right: tall #1d4a4f;
        background: #09191e;
    }

    #inbox-meta {
        height: 2;
        padding: 1 1 0 1;
    }

    #inbox-heading {
        width: 1fr;
        color: #5eead4;
        text-style: bold;
    }

    #inbox-count {
        width: auto;
        color: #86aeb2;
    }

    #search {
        margin: 0 1 1 1;
        background: #0e242a;
        color: #e6f4f3;
        border: round #28545a;
    }

    #search:focus {
        border: round #5eead4;
        background: #103037;
    }

    #inbox {
        height: 1fr;
        margin: 0 1 1 1;
        background: transparent;
        overflow-y: auto;
    }

    #inbox:focus {
        border: round #2f6f73;
    }

    ConversationItem {
        height: auto;
        min-height: 3;
        margin: 0 0 1 0;
        padding: 0 1;
        background: #0d2026;
        color: #d7e6e8;
        border-left: tall #28545a;
    }

    ConversationItem Vertical {
        height: auto;
    }

    ConversationItem Label {
        height: 1;
        width: 1fr;
        overflow: hidden;
        text-overflow: ellipsis;
    }

    ConversationItem.-highlight {
        background: #123a3e;
        border-left: tall #5eead4;
    }

    #inbox:focus ConversationItem.-highlight {
        background: #17494d;
        color: #ffffff;
    }

    #chat-pane {
        width: 1fr;
        height: 1fr;
        min-width: 0;
        background: #071418;
    }

    #chat-title {
        height: 2;
        padding: 1 2 0 2;
        color: #e6f4f3;
        text-style: bold;
        overflow: hidden;
        text-overflow: ellipsis;
    }

    #conversation {
        height: 1fr;
        min-height: 0;
        margin: 0 1;
        padding: 1 1;
        background: #0a1b20;
        color: #d7e6e8;
        border: round #28545a;
        scrollbar-color: #2f6f73 #0a1b20;
        scrollbar-size-vertical: 1;
    }

    #conversation:focus {
        border: round #5eead4;
    }

    #reply-bar {
        display: none;
        height: auto;
        max-height: 2;
        margin: 1 1 0 1;
        padding: 0 1;
        background: #0b2227;
        color: #86aeb2;
        overflow-y: auto;
    }

    #reply-bar.visible {
        display: block;
    }

    #composer {
        margin: 1;
        background: #0e242a;
        color: #e6f4f3;
        border: round #28545a;
    }

    #composer:focus {
        border: round #5eead4;
        background: #103037;
    }

    #composer:disabled {
        color: #86aeb2;
        border: round #1d4a4f;
        background: #0a1b20;
    }

    #status {
        height: auto;
        min-height: 1;
        max-height: 3;
        padding: 0 1;
        background: #0b2227;
        color: #a9c7ca;
        overflow-y: auto;
    }

    #status.busy {
        color: #5eead4;
    }

    #status.ok {
        color: #99f6e4;
    }

    #status.error {
        color: #fecdd3;
        background: #3b1720;
        text-style: bold;
    }

    #shortcuts {
        height: auto;
        min-height: 1;
        max-height: 3;
        padding: 0 1;
        background: #071418;
        color: #6f969b;
        overflow-y: auto;
    }

    Screen.narrow #header-context {
        display: none;
    }

    Screen.narrow #inbox-pane {
        width: 100%;
        min-width: 0;
        max-width: 100%;
        border-right: none;
    }

    Screen.narrow #chat-pane {
        display: none;
        width: 100%;
    }

    Screen.narrow.chat-open #inbox-pane {
        display: none;
    }

    Screen.narrow.chat-open #chat-pane {
        display: block;
    }

    Screen.narrow #chat-title {
        padding: 1 1 0 1;
    }

    Screen.narrow #conversation {
        margin: 0;
    }

    Screen.narrow #composer {
        margin: 1 0;
    }
    """

    BINDINGS = [
        Binding("ctrl+q", "quit", "Quit", show=False),
        Binding("ctrl+r", "refresh", "Refresh", show=False),
        Binding("escape", "back", "Back", show=False),
        Binding("/", "search", "Search", show=False),
        Binding("f2", "emoji", "Emoji", show=False),
        Binding("f3", "send_image", "Send image", show=False),
        Binding("f4", "send_file", "Send file", show=False),
        Binding("f5", "save_attachment", "Save attachment", show=False),
    ]

    def __init__(self, backend: Backend, *, demo: bool = False) -> None:
        super().__init__()
        self.backend = backend
        self.demo = demo
        self.close_error: Exception | None = None

        self._conversations: list[Conversation] = []
        self._visible_conversations: list[Conversation] = []
        self._selected_id: str | None = None
        self._highlighted_id: str | None = None
        self._rendered_thread_id: str | None = None
        self._current_messages: list[Message] = []
        self._message_cursor_id: str | None = None
        self._message_cursor_thread_id: str | None = None
        self._rendered_cursor_id: str | None = None
        self._reply_target: tuple[str, str, ReplyTo] | None = None
        self._drafts: dict[str, str] = {}
        self._pending_composer_values: list[str] = []

        self._backend_lock = asyncio.Lock()
        self._inbox_lock = asyncio.Lock()
        self._conversation_generation = 0
        self._message_generation = 0
        self._send_generation = 0
        self._transfer_generation = 0
        self._modal_generation = 0
        self._started = False
        self._shutting_down = False
        self._close_started = False
        self._sending = False
        self._transferring = False
        self._modal_depth = 0
        self._refreshing = False
        self._loading_messages = False
        self._auto_refresh_running = False
        self._focus_composer_when_idle = False

        self._ui_ready = False
        self._width = 80
        self._status_priority = 0
        self._refresh_timer: Timer | None = None

    def compose(self) -> ComposeResult:
        context = "DEMO | loading conversations" if self.demo else "LIVE | loading conversations"
        yield Horizontal(
            Static(Text("M/TUI", style="bold"), id="brand"),
            Static(Text(context), id="header-context"),
            id="header",
        )
        yield Horizontal(
            Vertical(
                Horizontal(
                    Static(Text("INBOX", style="bold"), id="inbox-heading"),
                    Static(Text("0"), id="inbox-count"),
                    id="inbox-meta",
                ),
                Input(placeholder="Search conversations", id="search"),
                ListView(id="inbox"),
                id="inbox-pane",
            ),
            Vertical(
                Static(Text("No conversation open"), id="chat-title"),
                ConversationLog(
                    id="conversation",
                    markup=False,
                    highlight=False,
                    wrap=True,
                    min_width=0,
                    max_lines=2000,
                ),
                Static(Text(""), id="reply-bar", markup=False),
                ComposerInput(
                    placeholder="Select a conversation to reply",
                    id="composer",
                    disabled=True,
                    select_on_focus=False,
                ),
                id="chat-pane",
            ),
            id="panes",
        )
        yield Static(Text("Starting backend..."), id="status")
        yield Static(Text(""), id="shortcuts")

    async def on_mount(self) -> None:
        self._ui_ready = True
        self._width = self.size.width
        self._render_welcome()
        self._apply_responsive()
        self.query_one("#inbox", ListView).focus()
        await self._refresh_conversations(manual=True)
        if not self._shutting_down:
            self._refresh_timer = self.set_interval(
                self.AUTO_REFRESH_SECONDS,
                self._refresh_tick,
            )

    async def on_unmount(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        self._ui_ready = False
        self._conversation_generation += 1
        self._message_generation += 1
        self._send_generation += 1
        self._transfer_generation += 1
        self._modal_generation += 1
        if self._refresh_timer is not None:
            self._refresh_timer.stop()
            self._refresh_timer = None
        async with self._backend_lock:
            if self._close_started:
                return
            self._close_started = True
            try:
                await self.backend.close()
            except Exception as exc:
                self.close_error = exc

    def on_resize(self, event: events.Resize) -> None:
        self._width = event.size.width
        if self._ui_ready:
            self._apply_responsive()

    def _apply_responsive(self) -> None:
        self.screen.set_class(self._width < self.NARROW_WIDTH, "narrow")
        self.screen.set_class(self._selected_id is not None, "chat-open")
        self._update_shortcuts()

    def _update_shortcuts(self) -> None:
        if not self._ui_ready:
            return
        narrow = self._width < self.NARROW_WIDTH
        actions = "F2 emoji | F3 image | F4 file | F5 save"
        if self._message_cursor_id is not None:
            value = (
                "Up/Down select | r reply | e react | u unsend (own only) | "
                "Enter/Esc composer\nCtrl+r refresh | Ctrl+q quit"
            )
        elif self._reply_target is not None:
            value = (
                f"{actions} | Enter send reply | Esc cancel reply\n"
                "Up select message | Ctrl+r refresh | Ctrl+q quit"
            )
        elif narrow and self._selected_id is not None:
            value = (
                f"{actions}\nEnter send | Up select message | Esc inbox | "
                "Ctrl+r refresh | Ctrl+q quit"
            )
        elif narrow:
            value = (
                f"Enter open | / search | Ctrl+r refresh | Ctrl+q quit\n"
                f"{actions} (open a chat first)"
            )
        elif self._selected_id is not None:
            value = (
                f"{actions} | Enter send | Up select message | Esc back\n"
                "/ search | Ctrl+r refresh | Ctrl+q quit"
            )
        else:
            value = (
                f"Enter open | / search | Ctrl+r refresh | Ctrl+q quit\n"
                f"{actions} (open a chat first)"
            )
        self.query_one("#shortcuts", Static).update(Text(value))

    def _set_status(
        self,
        message: str,
        *,
        tone: str = "info",
        priority: int = 0,
        force: bool = False,
    ) -> None:
        if not self._ui_ready:
            return
        if not force and priority < self._status_priority:
            return
        self._status_priority = priority
        status = self.query_one("#status", Static)
        status.update(Text(message))
        status.set_class(tone == "busy", "busy")
        status.set_class(tone == "ok", "ok")
        status.set_class(tone == "error", "error")

    @staticmethod
    def _exception_text(exc: Exception) -> str:
        return str(exc) or exc.__class__.__name__

    async def _ensure_started_locked(self) -> None:
        if not self._started:
            await self.backend.start()
            self._started = True

    def _filtered_conversations(self) -> list[Conversation]:
        query = self.query_one("#search", Input).value.strip().casefold()
        if not query:
            return list(self._conversations)
        return [
            conversation
            for conversation in self._conversations
            if query
            in " ".join(
                (
                    str(conversation.id),
                    str(conversation.title),
                    str(conversation.preview),
                )
            ).casefold()
        ]

    async def _rebuild_inbox(self) -> None:
        if not self._ui_ready or self._shutting_down:
            return
        inbox = self.query_one("#inbox", ListView)
        async with self._inbox_lock:
            if not self._ui_ready or self._shutting_down:
                return
            filtered = self._filtered_conversations()
            previous_id = self._selected_id or self._highlighted_id
            had_focus = inbox.has_focus
            scroll_offset = inbox.scroll_offset
            await inbox.clear()
            self._visible_conversations = filtered
            items = [ConversationItem(conversation) for conversation in filtered]
            if items:
                await inbox.extend(items)
            index = next(
                (
                    position
                    for position, conversation in enumerate(filtered)
                    if conversation.id == previous_id
                ),
                None,
            )
            if index is None and filtered:
                index = 0
            inbox.index = index
            self._highlighted_id = (
                str(filtered[index].id) if index is not None else None
            )
            count = self.query_one("#inbox-count", Static)
            count.update(Text(f"{len(filtered)}/{len(self._conversations)}"))
            if had_focus:
                inbox.focus()
            self.call_after_refresh(
                self._restore_inbox_scroll,
                inbox,
                scroll_offset,
            )

    def _restore_inbox_scroll(self, inbox: ListView, offset: Offset) -> None:
        if self._shutting_down or not self._ui_ready:
            return
        inbox.scroll_to(x=offset.x, y=offset.y, animate=False)

    def _save_draft(self) -> None:
        if not self._ui_ready or self._selected_id is None:
            return
        value = self.query_one("#composer", Input).value
        if value:
            self._drafts[self._selected_id] = value
        else:
            self._drafts.pop(self._selected_id, None)

    def _set_composer_value(self, value: str) -> None:
        composer = self.query_one("#composer", Input)
        if composer.value == value:
            return
        self._pending_composer_values.append(value)
        composer.value = value

    def _update_reply_bar(self) -> None:
        if not self._ui_ready:
            return
        bar = self.query_one("#reply-bar", Static)
        target = self._reply_target
        if target is None:
            bar.set_class(False, "visible")
            bar.update(Text(""))
        else:
            _, _, reply_to = target
            bar.set_class(True, "visible")
            bar.update(Text(f"Replying to {reply_to.sender}: {reply_to.text}"))
        self._update_shortcuts()

    def _clear_reply_target(self) -> None:
        self._reply_target = None
        self._update_reply_bar()

    def _clear_message_selection(self) -> None:
        self._message_cursor_id = None
        self._message_cursor_thread_id = None

    def _selectable_message_ids(self) -> list[str]:
        return list(
            dict.fromkeys(
                message.id for message in self._current_messages if message.id
            )
        )

    def _message_for_cursor(self) -> Message | None:
        if (
            self._selected_id is None
            or self._message_cursor_id is None
            or self._message_cursor_thread_id != self._selected_id
        ):
            return None
        for message in self._current_messages:
            if message.id == self._message_cursor_id:
                return message
        return None

    def _refresh_message_render(self) -> None:
        thread_id = self._selected_id
        if (
            thread_id is not None
            and self._rendered_thread_id == thread_id
        ):
            self._render_messages(
                thread_id,
                self._current_messages,
                preserve_scroll=True,
            )
        self._update_shortcuts()

    def _handle_composer_up(self, event: events.Key) -> bool:
        if (
            event.key != "up"
            or self._shutting_down
            or self._modal_depth
            or self._sending
            or self._transferring
            or self._selected_id is None
            or self._rendered_thread_id != self._selected_id
            or self._loading_messages
        ):
            return False
        event.stop()
        event.prevent_default()
        self._select_latest_message()
        return True

    def _select_latest_message(self) -> None:
        message_ids = self._selectable_message_ids()
        if self._selected_id is None or not message_ids:
            self._set_status(
                "No messages with stable IDs are available to select.",
                tone="busy",
                priority=1,
                force=True,
            )
            return
        self._save_draft()
        self._message_cursor_thread_id = self._selected_id
        self._message_cursor_id = message_ids[-1]
        self.query_one("#conversation", ConversationLog).focus()
        self._refresh_message_render()
        self._set_status(
            "Message selected. Up/Down move; r replies; e reacts; u unsends own; Esc keeps the draft.",
            priority=1,
            force=True,
        )

    def _move_message_selection(self, delta: int) -> None:
        message_ids = self._selectable_message_ids()
        current_id = self._message_cursor_id
        if current_id not in message_ids:
            return
        current_index = message_ids.index(current_id)
        new_index = max(0, min(len(message_ids) - 1, current_index + delta))
        self._message_cursor_id = message_ids[new_index]
        self._refresh_message_render()

    def _exit_message_selection(self) -> None:
        thread_id = self._selected_id
        self._clear_message_selection()
        self._refresh_message_render()
        if thread_id is not None and not self._sending and not self._transferring:
            self.query_one("#composer", Input).focus()
        self._set_status(
            "Composer focused; draft preserved.",
            priority=1,
            force=True,
        )

    async def _handle_message_log_key(self, event: events.Key) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._message_cursor_id is None
            or not self.query_one("#conversation", ConversationLog).has_focus
        ):
            return
        if event.key in {"up", "down"}:
            event.stop()
            event.prevent_default()
            self._move_message_selection(-1 if event.key == "up" else 1)
        elif event.key in {"escape", "enter"}:
            event.stop()
            event.prevent_default()
            self._exit_message_selection()
        elif event.key == "r":
            event.stop()
            event.prevent_default()
            await self._begin_reply()
        elif event.key == "e":
            event.stop()
            event.prevent_default()
            await self._begin_reaction()
        elif event.key == "u":
            event.stop()
            event.prevent_default()
            await self._begin_unsend()

    def _action_message(self, action: str) -> tuple[str, str, Message] | None:
        thread_id = self._selected_id
        message = self._message_for_cursor()
        if thread_id is None or self._message_cursor_id is None or message is None:
            self._set_status(
                f"Select a message before using {action}.",
                tone="error",
                priority=2,
                force=True,
            )
            return None
        if self._sending or self._transferring:
            self._set_status(
                "Another action is already in progress; your draft is safe.",
                tone="busy",
                priority=1,
                force=True,
            )
            return None
        if message.unsent:
            self._set_status(
                "Unsent messages are not actionable.",
                tone="busy",
                priority=1,
                force=True,
            )
            return None
        return thread_id, str(message.id), message

    def _restore_action_focus(self, thread_id: str, message_id: str) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._sending
            or self._transferring
            or self._selected_id != thread_id
        ):
            return
        if (
            self._message_cursor_thread_id == thread_id
            and self._message_cursor_id == message_id
            and self._message_for_cursor() is not None
        ):
            self.query_one("#conversation", ConversationLog).focus()
        else:
            self.query_one("#composer", Input).focus()

    def _conversation_for(self, thread_id: str | None) -> Conversation | None:
        if thread_id is None:
            return None
        for conversation in self._conversations:
            if conversation.id == thread_id:
                return conversation
        return None

    def _title_for(self, thread_id: str) -> str:
        conversation = self._conversation_for(thread_id)
        return str(conversation.title) if conversation is not None else thread_id

    def _update_header(self) -> None:
        if not self._ui_ready:
            return
        mode = "DEMO" if self.demo else "LIVE"
        count = len(self._conversations)
        thread_id = self._selected_id
        conversation = self._conversation_for(thread_id)
        if thread_id is None:
            context = f"{mode} | {count} chats | no chat open"
        else:
            title = self._title_for(thread_id)
            encrypted = " | ENCRYPTED" if conversation and conversation.encrypted else ""
            context = f"{mode} | {count} chats | {title}{encrypted}"
            if self._rendered_thread_id == thread_id:
                context += f" | {len(self._current_messages)} messages"
        self.query_one("#header-context", Static).update(Text(context))

    def _set_chat_chrome(self) -> None:
        if not self._ui_ready:
            return
        thread_id = self._selected_id
        title = (
            self._title_for(thread_id)
            if thread_id is not None
            else "No conversation open"
        )
        conversation = self._conversation_for(thread_id)
        if conversation is not None and conversation.encrypted:
            title += " [ENCRYPTED]"
        self.query_one("#chat-title", Static).update(Text(title, style="bold"))
        composer = self.query_one("#composer", Input)
        composer.placeholder = (
            f"Message {title}"
            if thread_id is not None
            else "Select a conversation to reply"
        )
        composer.disabled = (
            self._sending or self._transferring or thread_id is None
        )
        self.screen.set_class(thread_id is not None, "chat-open")
        self._update_shortcuts()
        self._update_header()

    def _render_welcome(self) -> None:
        log = self.query_one("#conversation", ConversationLog)
        log.clear()
        log.write(Text("Select a conversation and press Enter to read it.", style="#86aeb2"))
        log.write(Text("Nothing is opened automatically.", style="#527a80"))
        self._rendered_thread_id = None
        self._current_messages = []
        self._clear_message_selection()
        self._rendered_cursor_id = None
        self._update_header()

    def _render_loading(self) -> None:
        log = self.query_one("#conversation", ConversationLog)
        log.clear()
        log.write(Text("Loading messages...", style="#5eead4"))
        self._rendered_thread_id = None
        self._current_messages = []
        self._clear_message_selection()
        self._rendered_cursor_id = None
        self._update_header()

    def _render_messages(
        self,
        thread_id: str,
        messages: list[Message],
        *,
        preserve_scroll: bool = False,
    ) -> None:
        selection_lost = False
        cursor_id = (
            self._message_cursor_id
            if self._message_cursor_thread_id == thread_id
            else None
        )
        if self._message_cursor_thread_id is not None and cursor_id is None:
            self._clear_message_selection()
            selection_lost = True
        elif cursor_id is not None and not any(
            message.id == cursor_id for message in messages
        ):
            self._clear_message_selection()
            cursor_id = None
            selection_lost = True
        same_thread = self._rendered_thread_id == thread_id
        if (
            same_thread
            and messages == self._current_messages
            and cursor_id == self._rendered_cursor_id
        ):
            return
        log = self.query_one("#conversation", ConversationLog)
        scroll_offset = log.scroll_offset if preserve_scroll and same_thread else None
        log.clear()
        if not messages:
            log.write(Text("No messages yet. Say hello.", style="#86aeb2"))
        for message in messages:
            selected = bool(message.id) and message.id == cursor_id
            sender = str(message.sender)
            if message.reply_to is not None:
                quoted = Text(
                    f"Reply to {message.reply_to.sender}: {message.reply_to.text}",
                    style="#86aeb2",
                )
                if selected:
                    quoted.stylize("reverse")
                log.write(quoted)
            line = Text()
            line.append(
                sender,
                style="bold #5eead4" if sender == "You" else "bold #f0abfc",
            )
            line.append("  ")
            if message.unsent:
                line.append("Message unsent", style="dim #86aeb2")
            else:
                line.append(str(message.text))
            if message.attachment_id and not message.unsent:
                line.append(
                    f" [attachment: {message.attachment_id}]",
                    style="#86aeb2",
                )
            if selected:
                line.stylize("reverse")
            log.write(line)
            if message.reactions and not message.unsent:
                reaction_line = Text("Reactions: ", style="#86aeb2")
                for position, reaction in enumerate(message.reactions):
                    if position:
                        reaction_line.append("  ")
                    label = f"{reaction.emoji} {reaction.count}"
                    if reaction.mine:
                        label += " (you)"
                    reaction_line.append(
                        label,
                        style="#5eead4" if reaction.mine else "#d7e6e8",
                    )
                if selected:
                    reaction_line.stylize("reverse")
                log.write(reaction_line)
        self._current_messages = list(messages)
        self._rendered_thread_id = thread_id
        self._rendered_cursor_id = cursor_id
        self._update_header()
        self._update_shortcuts()
        if selection_lost and log.has_focus:
            self.call_after_refresh(self._restore_composer_focus, thread_id)
        if scroll_offset is None:
            self.call_after_refresh(self._scroll_to_end, thread_id)
        else:
            self.call_after_refresh(
                self._restore_message_scroll,
                thread_id,
                scroll_offset,
            )

    def _scroll_to_end(self, thread_id: str) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._rendered_thread_id != thread_id
        ):
            return
        self.query_one("#conversation", ConversationLog).scroll_end(animate=False)

    def _restore_message_scroll(self, thread_id: str, offset: Offset) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._rendered_thread_id != thread_id
        ):
            return
        self.query_one("#conversation", ConversationLog).scroll_to(
            x=offset.x,
            y=offset.y,
            animate=False,
        )

    def _render_load_error(self, thread_id: str, exc: Exception) -> None:
        if self._rendered_thread_id == thread_id:
            return
        log = self.query_one("#conversation", ConversationLog)
        log.clear()
        log.write(Text("Could not load messages.", style="bold #fda4af"))
        log.write(Text(self._exception_text(exc)))
        log.write(Text("Press Ctrl+r to retry or Esc to go back.", style="#86aeb2"))

    async def _refresh_conversations(self, *, manual: bool = False) -> bool:
        if self._shutting_down or self._modal_depth:
            return False
        self._conversation_generation += 1
        generation = self._conversation_generation
        self._refreshing = True
        self._set_status(
            "Refreshing conversations...",
            tone="busy",
            priority=0,
            force=manual,
        )
        conversations: list[Conversation] | None = None
        error: Exception | None = None
        try:
            async with self._backend_lock:
                if (
                    self._shutting_down
                    or self._modal_depth
                    or generation != self._conversation_generation
                ):
                    return False
                await self._ensure_started_locked()
                conversations = await self.backend.conversations()
        except Exception as exc:
            error = exc
        finally:
            if generation == self._conversation_generation:
                self._refreshing = False

        if (
            self._shutting_down
            or self._modal_depth
            or generation != self._conversation_generation
        ):
            return False
        if error is not None:
            self._set_status(
                f"Refresh failed: {self._exception_text(error)}. Press Ctrl+r to retry.",
                tone="error",
                priority=2,
                force=manual,
            )
            return False

        updated = list(conversations or [])
        changed = updated != self._conversations
        self._conversations = updated
        self._save_draft()
        if changed:
            await self._rebuild_inbox()
            self._set_chat_chrome()
        else:
            self._update_header()
        self._set_status(
            f"{len(self._conversations)} conversations. Enter opens a chat; / searches.",
            tone="ok",
            priority=1 if manual else 0,
        )
        return True

    async def _load_messages(
        self,
        thread_id: str,
        *,
        generation: int | None = None,
        preserve_scroll: bool = False,
    ) -> None:
        if self._shutting_down or self._modal_depth:
            return
        if generation is None:
            self._message_generation += 1
            generation = self._message_generation
        self._loading_messages = True
        messages: list[Message] | None = None
        error: Exception | None = None
        try:
            async with self._backend_lock:
                if (
                    self._shutting_down
                    or self._modal_depth
                    or generation != self._message_generation
                ):
                    return
                if thread_id != self._selected_id:
                    return
                await self._ensure_started_locked()
                messages = await self.backend.messages(thread_id)
        except Exception as exc:
            error = exc
        finally:
            if generation == self._message_generation:
                self._loading_messages = False

        if (
            self._shutting_down
            or self._modal_depth
            or generation != self._message_generation
            or thread_id != self._selected_id
        ):
            return
        if error is not None:
            self._render_load_error(thread_id, error)
            self._set_status(
                f"Could not load messages: {self._exception_text(error)}. Press Ctrl+r to retry.",
                tone="error",
                priority=2,
            )
            return
        self._render_messages(
            thread_id,
            list(messages or []),
            preserve_scroll=preserve_scroll,
        )
        self._set_status(
            f"{len(messages or [])} messages. Enter sends; Esc goes back.",
            tone="ok",
            priority=0 if preserve_scroll else 1,
        )

    async def _open_conversation(self, thread_id: str) -> None:
        if self._shutting_down:
            return
        composer = self.query_one("#composer", Input)
        if self._selected_id == thread_id:
            if self._message_cursor_id is not None:
                self._exit_message_selection()
            elif not self._sending and not self._transferring and not self._modal_depth:
                composer.focus()
            return

        self._save_draft()
        self._clear_reply_target()
        self._clear_message_selection()
        self._modal_generation += 1
        self._selected_id = str(thread_id)
        self._highlighted_id = str(thread_id)
        self._message_generation += 1
        generation = self._message_generation
        self._set_chat_chrome()
        self._set_composer_value(self._drafts.get(self._selected_id, ""))
        self._render_loading()
        self._set_status(
            f"Opening {self._title_for(self._selected_id)}...",
            tone="busy",
            priority=1,
            force=True,
        )
        if self._sending or self._transferring:
            self._focus_composer_when_idle = True
        elif not self._modal_depth:
            composer.focus()
        await self._load_messages(self._selected_id, generation=generation)

    async def _send_current(self) -> None:
        if self._shutting_down or self._modal_depth:
            return
        if self._transferring:
            self._set_status(
                "A transfer is already in progress; your draft is safe.",
                tone="busy",
                priority=1,
                force=True,
            )
            return
        if self._sending:
            self._set_status(
                "A send is already in progress; your draft is safe.",
                tone="busy",
                priority=1,
                force=True,
            )
            return
        thread_id = self._selected_id
        composer = self.query_one("#composer", Input)
        if thread_id is None:
            self._set_status(
                "Open a conversation before sending.",
                tone="error",
                priority=2,
                force=True,
            )
            return
        text = composer.value
        if not text.strip():
            self._set_status(
                "Type a message before pressing Enter.",
                tone="busy",
                priority=1,
                force=True,
            )
            return

        reply_target = self._reply_target
        if reply_target is not None and reply_target[0] != thread_id:
            self._clear_reply_target()
            reply_target = None
        self._save_draft()
        self._send_generation += 1
        send_generation = self._send_generation
        self._sending = True
        composer.disabled = True
        self._set_status(
            "Sending reply... composer locked to prevent duplicate sends."
            if reply_target is not None
            else "Sending... composer locked to prevent duplicate sends.",
            tone="busy",
            priority=1,
            force=True,
        )
        error: Exception | None = None
        try:
            try:
                async with self._backend_lock:
                    if self._shutting_down:
                        return
                    await self._ensure_started_locked()
                    if reply_target is None:
                        await self.backend.send(thread_id, text)
                    else:
                        await self.backend.reply(thread_id, reply_target[1], text)
            except Exception as exc:
                error = exc

            if self._shutting_down:
                return
            if error is not None:
                if self._drafts.get(thread_id) in (None, "", text):
                    self._drafts[thread_id] = text
                if self._selected_id == thread_id and not composer.value:
                    self._set_composer_value(text)
                action = "Reply" if reply_target is not None else "Send"
                self._set_status(
                    f"{action} failed: {self._exception_text(error)}. Draft kept; press Enter to retry.",
                    tone="error",
                    priority=2,
                    force=True,
                )
                return

            if reply_target is not None and self._reply_target == reply_target:
                self._clear_reply_target()
            if self._drafts.get(thread_id) == text:
                self._drafts.pop(thread_id, None)
            if self._selected_id == thread_id and composer.value == text:
                self._set_composer_value("")
                self._drafts.pop(thread_id, None)
            await self._refresh_conversations()
            if self._selected_id == thread_id and not self._shutting_down:
                await self._load_messages(thread_id)
            self._set_status(
                "Reply sent." if reply_target is not None else "Message sent.",
                tone="ok",
                priority=2,
                force=True,
            )
        finally:
            if send_generation == self._send_generation:
                self._sending = False
                if self._ui_ready and not self._shutting_down:
                    composer.disabled = (
                        self._transferring or self._selected_id is None
                    )
                    if not self._modal_depth and (
                        self._focus_composer_when_idle
                        and self._selected_id is not None
                        or self._selected_id == thread_id
                    ):
                        composer.focus()
                    self._focus_composer_when_idle = False

    async def _refresh_all(self, *, manual: bool = False) -> None:
        refreshed = await self._refresh_conversations(manual=manual)
        if not refreshed or self._shutting_down or self._modal_depth:
            return
        thread_id = self._selected_id
        if thread_id is not None:
            await self._load_messages(
                thread_id,
                preserve_scroll=not manual,
            )

    def _refresh_tick(self) -> None:
        if (
            self._shutting_down
            or self._auto_refresh_running
            or self._modal_depth
            or self._sending
            or self._transferring
        ):
            return
        self._auto_refresh_running = True
        self.run_worker(
            self._run_auto_refresh(),
            name="m-tui-auto-refresh",
            exclusive=False,
            exit_on_error=False,
        )

    async def _run_auto_refresh(self) -> None:
        try:
            await self._refresh_all()
        finally:
            self._auto_refresh_running = False

    def _action_thread(self, action: str) -> str | None:
        if self._shutting_down or self._modal_depth:
            return None
        thread_id = self._selected_id
        if thread_id is None:
            self._set_status(
                f"Open a conversation before using {action}.",
                tone="error",
                priority=2,
                force=True,
            )
            return None
        if self._sending or self._transferring:
            self._set_status(
                "A send or transfer is already in progress; your draft is safe.",
                tone="busy",
                priority=1,
                force=True,
            )
            return None
        return thread_id

    def _restore_composer_focus(self, thread_id: str) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._sending
            or self._transferring
            or self._selected_id != thread_id
        ):
            return
        self.query_one("#composer", Input).focus()

    async def _push_modal(
        self,
        screen: ModalScreen[str | None],
        thread_id: str,
        callback: Callable[[str | None], Awaitable[None]],
    ) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._selected_id != thread_id
        ):
            return
        self._save_draft()
        self._modal_generation += 1
        generation = self._modal_generation
        self._modal_depth += 1

        async def closed(result: str | None) -> None:
            self._modal_depth = max(0, self._modal_depth - 1)
            if self._shutting_down:
                return
            if (
                generation == self._modal_generation
                and self._selected_id == thread_id
            ):
                await callback(result)
            if (
                not self._shutting_down
                and not self._modal_depth
                and not self._loading_messages
                and self._selected_id is not None
                and self._rendered_thread_id != self._selected_id
            ):
                await self._load_messages(
                    self._selected_id,
                    preserve_scroll=True,
                )

        await self.push_screen(screen, closed)

    async def action_emoji(self) -> None:
        thread_id = self._action_thread("F2 emoji")
        if thread_id is None:
            return
        composer = self.query_one("#composer", Input)
        cursor_position = composer.cursor_position
        await self._push_modal(
            EmojiPicker(),
            thread_id,
            lambda result: self._emoji_closed(
                thread_id,
                cursor_position,
                result,
            ),
        )

    async def _emoji_closed(
        self,
        thread_id: str,
        cursor_position: int,
        result: str | None,
    ) -> None:
        composer = self.query_one("#composer", Input)
        if result is None:
            self._set_status(
                "Emoji cancelled; draft kept.",
                tone="info",
                priority=2,
                force=True,
            )
        else:
            composer.cursor_position = min(cursor_position, len(composer.value))
            composer.insert_text_at_cursor(result)
            self._save_draft()
            self._set_status(
                "Emoji inserted at the cursor; draft preserved.",
                tone="ok",
                priority=2,
                force=True,
            )
        self.call_after_refresh(self._restore_composer_focus, thread_id)

    async def _begin_reply(self) -> None:
        captured = self._action_message("reply")
        if captured is None:
            return
        thread_id, message_id, message = captured
        preview = message.text
        if not preview:
            preview = (
                "Shared an attachment"
                if message.attachment_id
                else "Unavailable message"
            )
        self._save_draft()
        self._reply_target = (
            thread_id,
            message_id,
            ReplyTo(sender=str(message.sender), text=preview[:120]),
        )
        self._clear_message_selection()
        self._refresh_message_render()
        self._update_reply_bar()
        self.query_one("#composer", Input).focus()
        self._set_status(
            "Reply target captured. Enter sends the reply; Esc cancels it and keeps the draft.",
            priority=1,
            force=True,
        )

    async def _begin_reaction(self) -> None:
        captured = self._action_message("reaction")
        if captured is None:
            return
        thread_id, message_id, message = captured
        can_remove = any(reaction.mine for reaction in message.reactions)
        await self._push_modal(
            EmojiPicker(allow_remove=can_remove),
            thread_id,
            lambda result: self._reaction_closed(thread_id, message_id, result),
        )

    async def _reaction_closed(
        self,
        thread_id: str,
        message_id: str,
        result: str | None,
    ) -> None:
        if result is None:
            self._set_status(
                "Reaction cancelled; draft preserved.",
                priority=2,
                force=True,
            )
            self.call_after_refresh(self._restore_action_focus, thread_id, message_id)
            return
        await self._perform_message_action(thread_id, message_id, "react", result)

    async def _begin_unsend(self) -> None:
        captured = self._action_message("unsend")
        if captured is None:
            return
        thread_id, message_id, message = captured
        if not message.from_me and message.sender != "You":
            self._set_status(
                "Only your own messages can be unsent.",
                tone="error",
                priority=2,
                force=True,
            )
            return
        await self._push_modal(
            ConfirmUnsendDialog(message),
            thread_id,
            lambda result: self._unsend_closed(thread_id, message_id, result),
        )

    async def _unsend_closed(
        self,
        thread_id: str,
        message_id: str,
        result: str | None,
    ) -> None:
        if result != "unsend":
            self._set_status(
                "Unsend cancelled; message and draft preserved.",
                priority=2,
                force=True,
            )
            self.call_after_refresh(self._restore_action_focus, thread_id, message_id)
            return
        await self._perform_message_action(thread_id, message_id, "unsend")

    async def _perform_message_action(
        self,
        thread_id: str,
        message_id: str,
        operation: str,
        emoji: str = "",
    ) -> None:
        if operation not in {"react", "unsend"}:
            raise ValueError(f"unknown message action: {operation}")
        if (
            self._shutting_down
            or self._modal_depth
            or self._selected_id != thread_id
            or self._sending
            or self._transferring
        ):
            return
        label = "Reaction" if operation == "react" else "Unsend"
        self._send_generation += 1
        generation = self._send_generation
        self._sending = True
        self._set_chat_chrome()
        self._set_status(
            f"{label} in progress... composer locked to prevent duplicate actions.",
            tone="busy",
            priority=1,
            force=True,
        )
        error: Exception | None = None
        try:
            try:
                async with self._backend_lock:
                    if self._shutting_down:
                        return
                    await self._ensure_started_locked()
                    if operation == "react":
                        await self.backend.react(thread_id, message_id, emoji)
                    else:
                        await self.backend.unsend(thread_id, message_id)
            except Exception as exc:
                error = exc

            if self._shutting_down:
                return
            if error is not None:
                self._set_status(
                    f"{label} failed: {self._exception_text(error)}. "
                    "Draft kept; no automatic retry was attempted.",
                    tone="error",
                    priority=2,
                    force=True,
                )
                return

            await self._refresh_conversations()
            if self._selected_id == thread_id and not self._shutting_down:
                await self._load_messages(thread_id, preserve_scroll=True)
            self._set_status(
                "Reaction updated." if operation == "react" else "Message unsent.",
                tone="ok",
                priority=2,
                force=True,
            )
        finally:
            if generation == self._send_generation:
                self._sending = False
                if self._ui_ready and not self._shutting_down:
                    self._set_chat_chrome()
                    self.call_after_refresh(
                        self._restore_action_focus,
                        thread_id,
                        message_id,
                    )

    async def action_send_image(self) -> None:
        await self._open_upload("image")

    async def action_send_file(self) -> None:
        await self._open_upload("file")

    async def action_image(self) -> None:
        await self.action_send_image()

    async def action_file(self) -> None:
        await self.action_send_file()

    async def _open_upload(self, kind: str) -> None:
        label = "image" if kind == "image" else "file"
        thread_id = self._action_thread(f"F{3 if kind == 'image' else 4} {label}")
        if thread_id is None:
            return
        await self._push_modal(
            TransferDialog(kind, self._title_for(thread_id)),
            thread_id,
            lambda path: self._upload_closed(thread_id, kind, path),
        )

    async def _upload_closed(
        self,
        thread_id: str,
        kind: str,
        path: str | None,
    ) -> None:
        label = "Image" if kind == "image" else "File"
        if path is None:
            self._set_status(
                f"{label} send cancelled; draft kept.",
                priority=2,
                force=True,
            )
            self.call_after_refresh(self._restore_composer_focus, thread_id)
            return
        await self._send_attachment(
            thread_id,
            path,
            image=kind == "image",
        )

    async def _send_attachment(
        self,
        thread_id: str,
        path: str,
        *,
        image: bool,
    ) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._selected_id != thread_id
            or self._sending
            or self._transferring
        ):
            return
        label = "Image" if image else "File"
        self._transfer_generation += 1
        generation = self._transfer_generation
        self._transferring = True
        self._set_chat_chrome()
        self._set_status(
            f"Sending {label.lower()}... composer locked to prevent duplicate sends.",
            tone="busy",
            priority=1,
            force=True,
        )
        error: Exception | None = None
        try:
            try:
                async with self._backend_lock:
                    if (
                        self._shutting_down
                        or generation != self._transfer_generation
                        or self._selected_id != thread_id
                    ):
                        return
                    await self._ensure_started_locked()
                    await self.backend.send_attachment(
                        thread_id,
                        path,
                        image=image,
                    )
            except Exception as exc:
                error = exc

            if (
                self._shutting_down
                or generation != self._transfer_generation
                or self._selected_id != thread_id
            ):
                return
            if error is not None:
                self._set_status(
                    f"{label} send failed: {self._exception_text(error)}. Draft kept.",
                    tone="error",
                    priority=2,
                    force=True,
                )
                return

            await self._refresh_conversations()
            if self._selected_id == thread_id and not self._shutting_down:
                await self._load_messages(thread_id)
            self._set_status(
                f"{label} sent; draft preserved.",
                tone="ok",
                priority=2,
                force=True,
            )
        finally:
            if generation == self._transfer_generation:
                self._transferring = False
                if self._ui_ready and not self._shutting_down:
                    self._set_chat_chrome()
                    self.call_after_refresh(
                        self._restore_composer_focus,
                        thread_id,
                    )

    async def action_save_attachment(self) -> None:
        thread_id = self._action_thread("F5 save")
        if thread_id is None:
            return
        if self._rendered_thread_id != thread_id or self._loading_messages:
            self._set_status(
                "Messages are still loading; try F5 again shortly.",
                tone="busy",
                priority=1,
                force=True,
            )
            return
        attachments = [
            message
            for message in self._current_messages
            if message.attachment_id
        ]
        if not attachments:
            self._set_status(
                "No attachments in the current messages.",
                priority=1,
                force=True,
            )
            return
        if len(attachments) == 1:
            await self._open_save_destination(
                thread_id,
                str(attachments[0].attachment_id),
            )
            return
        await self._push_modal(
            AttachmentPicker(attachments, self._title_for(thread_id)),
            thread_id,
            lambda result: self._attachment_chosen(thread_id, result),
        )

    async def action_save(self) -> None:
        await self.action_save_attachment()

    async def _attachment_chosen(
        self,
        thread_id: str,
        result: str | None,
    ) -> None:
        if result is None:
            self._set_status(
                "Save cancelled; draft kept.",
                priority=2,
                force=True,
            )
            self.call_after_refresh(self._restore_composer_focus, thread_id)
            return
        if not any(
            message.attachment_id == result
            for message in self._current_messages
        ):
            self._set_status(
                "That attachment is no longer current; refresh and try again.",
                tone="error",
                priority=2,
                force=True,
            )
            return
        await self._open_save_destination(thread_id, result)

    async def _open_save_destination(
        self,
        thread_id: str,
        attachment_id: str,
    ) -> None:
        await self._push_modal(
            TransferDialog("save", self._title_for(thread_id)),
            thread_id,
            lambda path: self._download_closed(
                thread_id,
                attachment_id,
                path,
            ),
        )

    async def _download_closed(
        self,
        thread_id: str,
        attachment_id: str,
        path: str | None,
    ) -> None:
        if path is None:
            self._set_status(
                "Save cancelled; draft kept.",
                priority=2,
                force=True,
            )
            self.call_after_refresh(self._restore_composer_focus, thread_id)
            return
        if not any(
            message.attachment_id == attachment_id
            for message in self._current_messages
        ):
            self._set_status(
                "That attachment is no longer current; refresh and try again.",
                tone="error",
                priority=2,
                force=True,
            )
            return
        await self._download_attachment(thread_id, attachment_id, path)

    async def _download_attachment(
        self,
        thread_id: str,
        attachment_id: str,
        path: str,
    ) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._selected_id != thread_id
            or self._sending
            or self._transferring
        ):
            return
        self._transfer_generation += 1
        generation = self._transfer_generation
        self._transferring = True
        self._set_chat_chrome()
        self._set_status(
            "Saving attachment...",
            tone="busy",
            priority=1,
            force=True,
        )
        error: Exception | None = None
        try:
            try:
                async with self._backend_lock:
                    if (
                        self._shutting_down
                        or generation != self._transfer_generation
                        or self._selected_id != thread_id
                    ):
                        return
                    await self._ensure_started_locked()
                    await self.backend.download(thread_id, attachment_id, path)
            except Exception as exc:
                error = exc

            if (
                self._shutting_down
                or generation != self._transfer_generation
                or self._selected_id != thread_id
            ):
                return
            if error is not None:
                self._set_status(
                    f"Save failed: {self._exception_text(error)}",
                    tone="error",
                    priority=2,
                    force=True,
                )
                return
            self._set_status(
                f"Attachment saved to {path}",
                tone="ok",
                priority=2,
                force=True,
            )
        finally:
            if generation == self._transfer_generation:
                self._transferring = False
                if self._ui_ready and not self._shutting_down:
                    self._set_chat_chrome()
                    self.call_after_refresh(
                        self._restore_composer_focus,
                        thread_id,
                    )

    def action_search(self) -> None:
        if self._shutting_down or self._modal_depth:
            return
        if self._width < self.NARROW_WIDTH and self._selected_id is not None:
            self._clear_message_selection()
            self._clear_reply_target()
            self.action_back()
        self._set_status(
            "Search conversations; Enter opens the first match.",
            priority=1,
            force=True,
        )
        self.query_one("#search", Input).focus()

    def action_back(self) -> None:
        if self._shutting_down or self._modal_depth:
            return
        if self._message_cursor_id is not None:
            self._exit_message_selection()
            return
        if self._reply_target is not None:
            self._save_draft()
            self._clear_reply_target()
            if self._selected_id is not None:
                self.query_one("#composer", Input).focus()
            self._set_status(
                "Reply cancelled; draft preserved.",
                priority=2,
                force=True,
            )
            return
        if self._selected_id is not None:
            self._save_draft()
            self._clear_reply_target()
            self._clear_message_selection()
            self._modal_generation += 1
            self._selected_id = None
            self._message_generation += 1
            self._set_composer_value("")
            self._render_welcome()
            self._set_chat_chrome()
            self._set_status(
                "Inbox. Enter opens a chat; / searches.",
                priority=1,
                force=True,
            )
            self.query_one("#inbox", ListView).focus()
            return
        search = self.query_one("#search", Input)
        if search.value:
            search.value = ""
        self.query_one("#inbox", ListView).focus()

    async def action_refresh(self) -> None:
        await self._refresh_all(manual=True)

    async def on_list_view_selected(self, event: ListView.Selected) -> None:
        if event.list_view.id != "inbox":
            return
        item = event.item
        if not isinstance(item, ConversationItem):
            return
        if item.conversation_id not in {
            str(conversation.id) for conversation in self._visible_conversations
        }:
            return
        await self._open_conversation(item.conversation_id)

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        if event.list_view.id != "inbox":
            return
        if isinstance(event.item, ConversationItem):
            self._highlighted_id = event.item.conversation_id

    async def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "search":
            await self._rebuild_inbox()
            return
        if event.input.id != "composer":
            return
        if (
            self._pending_composer_values
            and event.value == self._pending_composer_values[0]
        ):
            self._pending_composer_values.pop(0)
            return
        composer = self.query_one("#composer", Input)
        if event.value != composer.value or self._selected_id is None:
            return
        if event.value:
            self._drafts[self._selected_id] = event.value
        else:
            self._drafts.pop(self._selected_id, None)

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "search":
            filtered = self._filtered_conversations()
            if not filtered:
                self._set_status(
                    "No conversation matches. Edit the search or press Ctrl+r.",
                    tone="error",
                    priority=2,
                    force=True,
                )
                return
            await self._open_conversation(str(filtered[0].id))
            return
        if event.input.id == "composer":
            await self._send_current()


__all__ = ["MessengerApp"]
