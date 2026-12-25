from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from rich.text import Text
from textual.widgets import Input, Static

from m_tui import gc_tune
from m_tui.media import media_cache_key
from m_tui.media_viewer import MediaViewer
from m_tui.message_window import WindowSlice
from m_tui.models import Conversation, Message
from m_tui.rendering.changes import removed_attachments
from m_tui.runtime import RuntimeResources
from m_tui.services.refresh import messages as read_messages
from m_tui.state.composer import ComposerState
from m_tui.state.conversation import ConversationState
from m_tui.state.downloads import DownloadsState
from m_tui.state.history import HistoryState
from m_tui.state.lifecycle import LifecycleState
from m_tui.state.media import MediaState
from m_tui.state.selection import SelectionState
from m_tui.state.thumbnails import ThumbnailsState
from m_tui.ui.ports import TextualPorts
from m_tui.ui.widgets.conversation import ConversationView

if TYPE_CHECKING:
    from m_tui.controllers.attachments import AttachmentsController
    from m_tui.controllers.composer import ComposerController
    from m_tui.controllers.history import HistoryController
    from m_tui.controllers.inbox import InboxController
    from m_tui.controllers.memory import MemoryController
    from m_tui.controllers.new_messages import NewMessagesController
    from m_tui.controllers.playback import PlaybackController
    from m_tui.controllers.selection import SelectionController
    from m_tui.controllers.window_controller import WindowController
    from m_tui.media_runtime.invalidation import InvalidationController
    from m_tui.media_runtime.queue import QueueController
    from m_tui.media_runtime.viewport import ViewportController
    from m_tui.rendering.messages import MessagesRenderer
    from m_tui.rendering.terminal_runtime import TerminalImagesRenderer
    from m_tui.services.session import SessionController
    from m_tui.ui.status import StatusController


@dataclass(kw_only=True, eq=False, repr=False)
class ConversationController:
    attachments: AttachmentsController = field(init=False)
    composer: ComposerController = field(init=False)
    composer_state: ComposerState
    conversation_state: ConversationState
    downloads: DownloadsState
    history: HistoryController
    history_state: HistoryState
    inbox: InboxController
    invalidation: InvalidationController
    lifecycle: LifecycleState
    media_state: MediaState
    memory: MemoryController
    messages: MessagesRenderer
    new_messages: NewMessagesController
    playback: PlaybackController
    queue: QueueController
    resources: RuntimeResources
    selection: SelectionController
    selection_state: SelectionState
    session: SessionController
    status: StatusController
    terminal_images: TerminalImagesRenderer
    thumbnails: ThumbnailsState
    ui: TextualPorts
    viewport: ViewportController
    window_controller: WindowController

    def _conversation_for(self, thread_id: str | None) -> Conversation | None:
        if thread_id is None:
            return None
        for conversation in self.conversation_state.conversations:
            if conversation.id == thread_id:
                return conversation
        return None

    def _title_for(self, thread_id: str) -> str:
        conversation = self._conversation_for(thread_id)
        return str(conversation.title) if conversation is not None else thread_id

    def _set_chat_chrome(self) -> None:
        if not self.lifecycle.ui_ready:
            return
        thread_id = self.conversation_state.selected_id
        title = self._title_for(thread_id) if thread_id is not None else "No conversation open"
        self.inbox._update_static_text(
            self.ui.query_one("#chat-title", Static),
            Text(title, style="bold"),
            layout=False,
        )
        composer = self.ui.query_one("#composer", Input)
        placeholder = (
            f"Message {title}" if thread_id is not None else "Select a conversation to reply"
        )
        if composer.placeholder != placeholder:
            composer.placeholder = placeholder
        disabled = (
            self.composer_state.sending or self.composer_state.transferring or thread_id is None
        )
        if composer.disabled != disabled:
            composer.disabled = disabled
        chat_open = thread_id is not None
        if self.ui.screen().has_class("chat-open") != chat_open:
            self.ui.screen().set_class(chat_open, "chat-open")
        self.status._update_shortcuts()

    def _clear_conversation_view(self) -> ConversationView:
        self.playback._stop_inline()
        self.playback._stop_audio(restore=False)
        self.window_controller._cancel_window_trim()
        self.new_messages._clear_new_messages()
        self.history_state.window_extension_pending = False
        self.history_state.window_extension_token += 1
        self.history_state.message_window = WindowSlice(0, 0, ())
        view = self.ui.query_one("#conversation", ConversationView)
        self.resources._message_widgets.clear()
        self.resources._media_groups.clear()
        view.remove_children()
        return view

    def _render_welcome(self) -> None:
        view = self._clear_conversation_view()
        view.mount(
            Static(Text("Select a conversation and press Enter to read it.", style="#86aeb2"))
        )
        view.mount(Static(Text("Nothing is opened automatically.", style="#527a80")))
        self.conversation_state.rendered_thread_id = None
        self.conversation_state.current_messages = []
        self.thumbnails.reply_targets = {}
        self.thumbnails.reply_thumb_targets = {}
        self.selection._clear_message_selection()
        self.selection_state.rendered_cursor_id = None
        self.history._update_history_status()

    def _render_loading(self) -> None:
        view = self._clear_conversation_view()
        view.mount(Static(Text("Loading messages...", style="#5eead4")))
        self.conversation_state.rendered_thread_id = None
        self.conversation_state.current_messages = []
        self.thumbnails.reply_targets = {}
        self.thumbnails.reply_thumb_targets = {}
        self.selection._clear_message_selection()
        self.selection_state.rendered_cursor_id = None
        self.history._update_history_status()

    def _render_load_error(self, thread_id: str, exc: Exception) -> None:
        if self.conversation_state.rendered_thread_id == thread_id:
            return
        view = self._clear_conversation_view()
        view.mount(Static(Text("Could not load messages.", style="bold #fda4af")))
        view.mount(Static(Text(self.status._exception_text(exc))))
        view.mount(Static(Text("Press Ctrl+r to retry or Esc to go back.", style="#86aeb2")))
        self.history._update_history_status()

    async def _load_messages(
        self,
        thread_id: str,
        *,
        generation: int | None = None,
        preserve_scroll: bool = False,
        refresh: bool = False,
    ) -> None:
        if self.lifecycle.shutting_down or self.lifecycle.modal_depth:
            return
        if generation is None:
            self.conversation_state.message_generation += 1
            generation = self.conversation_state.message_generation
        self.conversation_state.loading_messages = True
        messages: list[Message] | None = None
        error: Exception | None = None
        try:
            snapshot = await read_messages(
                self.session,
                lambda: (
                    not self.lifecycle.shutting_down
                    and not self.lifecycle.modal_depth
                    and generation == self.conversation_state.message_generation
                    and thread_id == self.conversation_state.selected_id
                ),
                thread_id,
                refresh,
            )
            messages, error = snapshot.items, snapshot.error
            if messages is None and error is None:
                return
        finally:
            if generation == self.conversation_state.message_generation:
                self.conversation_state.loading_messages = False

        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or generation != self.conversation_state.message_generation
            or thread_id != self.conversation_state.selected_id
        ):
            return
        if error is not None:
            self._render_load_error(thread_id, error)
            self.status._set_status(
                f"Could not load messages: {self.status._exception_text(error)}. Press Ctrl+r to retry.",
                tone="error",
                priority=2,
            )
            return
        new_messages = list(messages or [])
        player = self.resources._inline_player
        if player is not None and player.thread_id == thread_id:
            attachment_id = str(player.message_widget.widget_key[1])
            current = next(
                (
                    m
                    for m in new_messages
                    if str(m.id) == player.message_id and str(m.attachment_id) == attachment_id
                ),
                None,
            )
            kind = (current.attachment_kind or "file") if current is not None else "file"
            detected = self.media_state.media_detected.get(player.cache_key, kind)
            kind_changed = kind not in {"video", "gif"} and not (
                player.loop and kind == "image" and detected == "gif"
            )
            if (
                current is None
                or current.unsent
                or not current.attachment_id
                or kind_changed
                or media_cache_key(thread_id, str(current.attachment_id)) != player.cache_key
            ):
                self.playback._stop_inline()
        audio = self.resources._audio_player
        if audio is not None and audio.thread_id == thread_id:
            attachment_id = str(audio.widget_key[1])
            current = next(
                (
                    m
                    for m in new_messages
                    if str(m.id) == audio.message_id and str(m.attachment_id) == attachment_id
                ),
                None,
            )
            if (
                current is None
                or current.unsent
                or not current.attachment_id
                or (current.attachment_kind or "") != "audio"
                or media_cache_key(thread_id, str(current.attachment_id)) != audio.cache_key
            ):
                self.playback._stop_audio(restore=False)
        cursor_id = (
            self.selection_state.message_cursor_id
            if self.selection_state.message_cursor_thread_id == thread_id
            else None
        )
        selection_stable = (
            cursor_id == self.selection_state.rendered_cursor_id
            and not (
                self.selection_state.message_cursor_thread_id is not None and cursor_id is None
            )
            and (cursor_id is None or any(message.id == cursor_id for message in new_messages))
        )
        if (
            self.conversation_state.rendered_thread_id == thread_id
            and new_messages == self.conversation_state.current_messages
            and selection_stable
        ):
            if thread_id in self.history_state.history_hold:
                self.ui.call_after_refresh(self.history._apply_history_hold, thread_id)
            if self.downloads.media_retry_pending:
                self.queue._retry_pending_media_after_refresh(thread_id, new_messages)
            return
        self.lifecycle.last_activity_at = time.monotonic()
        self.lifecycle.idle_poll_skip = 0
        for old in removed_attachments(self.conversation_state.current_messages, new_messages):
            self.invalidation._invalidate_media_for_unsent(thread_id, old)
        self.composer._validate_reply_target(thread_id, new_messages)
        if preserve_scroll:
            self.new_messages._note_new_messages(thread_id, new_messages)
        self.messages._render_messages(thread_id, new_messages, preserve_scroll=preserve_scroll)
        self.new_messages._sync_new_messages_button()
        self.queue._retry_pending_media_after_refresh(thread_id, new_messages)
        self.status._set_status(
            f"{len(new_messages)} messages. Enter sends; Esc goes back.",
            tone="ok",
            priority=0 if preserve_scroll else 1,
        )

    async def _open_conversation(self, thread_id: str) -> None:
        if self.lifecycle.shutting_down:
            return
        if isinstance(self.ui.screen(), MediaViewer):
            self.ui.screen().action_force_close()
            try:
                async with asyncio.timeout(1.0):
                    while self.lifecycle.modal_depth:
                        await asyncio.sleep(0)
            except TimeoutError:
                return
        composer = self.ui.query_one("#composer", Input)
        self.ui.screen().set_class(False, "searching")
        if self.conversation_state.selected_id == thread_id:
            if self.selection_state.message_cursor_id is not None:
                self.selection._exit_message_selection()
            elif (
                not self.composer_state.sending
                and not self.composer_state.transferring
                and not self.lifecycle.modal_depth
            ):
                composer.focus()
            return

        self.playback._stop_inline()
        self.playback._stop_audio(restore=False)
        self.composer._save_draft()
        self.selection._clear_message_selection()
        self.lifecycle.modal_generation += 1
        previous_id = self.conversation_state.selected_id
        self.viewport._reset_media_culling(previous_id)
        self.terminal_images._prune_sixel_cache()
        # The closed chat's widgets and photos must become collectable:
        # unfreeze the GC heap, mark it dirty for the next idle collect,
        # and return freed memory to the OS.
        gc_tune.on_chat_switch()
        self.memory._gc_mark_dirty()
        self.memory._schedule_malloc_trim()
        self.conversation_state.selected_id = str(thread_id)
        self.conversation_state.open_token += 1
        self.composer_state.clipboard_generation += 1
        self.attachments._sync_staging_strip(preserve_pin=False)
        for item in self.resources._staging.items(self.conversation_state.selected_id):
            self.attachments._schedule_staged_thumbnail(self.conversation_state.selected_id, item)
        self.conversation_state.highlighted_id = str(thread_id)
        self.conversation_state.message_generation += 1
        generation = self.conversation_state.message_generation
        self.downloads.media_queue.clear()
        self.downloads.media_queue_thread = None
        # Reset per-chat history state; invalidate any in-flight request for
        # the previous chat so its late response cannot touch the new chat.
        self.history_state.history_generation += 1
        if previous_id is not None:
            self.history_state.history_loading.discard(previous_id)
            self.history_state.history_hold.pop(previous_id, None)
        self.history_state.history_hold.pop(thread_id, None)
        # Reset infinite-scroll gesture state for the new chat.
        self.history_state.history_gesture_failed = False
        self.history_state.history_pin_deferred = False
        self.history_state.history_request_at_top = True
        self._set_chat_chrome()
        draft = self.composer_state.drafts.get(self.conversation_state.selected_id, "")
        self.composer._set_composer_value(draft)
        # The composer is single-line; the cursor is part of the draft.
        cursor = self.composer_state.draft_cursors.get(self.conversation_state.selected_id)
        composer.cursor_position = len(draft) if cursor is None else min(cursor, len(draft))
        self.composer._restore_reply_draft()
        self._render_loading()
        self.status._set_status(
            f"Opening {self._title_for(self.conversation_state.selected_id)}...",
            tone="busy",
            priority=1,
            force=True,
        )
        if self.composer_state.sending or self.composer_state.transferring:
            self.lifecycle.focus_composer_when_idle = True
        elif not self.lifecycle.modal_depth:
            composer.focus()
        await self._load_messages(self.conversation_state.selected_id, generation=generation)
        if (
            self.conversation_state.selected_id == thread_id
            and generation == self.conversation_state.message_generation
        ):
            self.composer._validate_reply_target(
                thread_id, self.conversation_state.current_messages
            )
