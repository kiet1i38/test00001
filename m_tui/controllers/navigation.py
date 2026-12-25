from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from textual import events
from textual.widgets import Input, ListView

from m_tui import view_once as view_once_flow
from m_tui.runtime import RuntimeResources
from m_tui.state.composer import ComposerState
from m_tui.state.conversation import ConversationState
from m_tui.state.downloads import DownloadsState
from m_tui.state.history import HistoryState
from m_tui.state.lifecycle import LifecycleState
from m_tui.state.selection import SelectionState
from m_tui.ui.ports import TextualPorts
from m_tui.ui.widgets.conversation import ConversationView
from m_tui.ui.widgets.inputs import _PASTE_KEYS

if TYPE_CHECKING:
    from m_tui.controllers.attachments import AttachmentsController
    from m_tui.controllers.clipboard import ClipboardController
    from m_tui.controllers.composer import ComposerController
    from m_tui.controllers.conversation import ConversationController
    from m_tui.controllers.history import HistoryController
    from m_tui.controllers.inbox import InboxController
    from m_tui.controllers.message_actions import MessageActionsController
    from m_tui.controllers.new_messages import NewMessagesController
    from m_tui.controllers.playback import PlaybackController
    from m_tui.controllers.scroll import ScrollController
    from m_tui.controllers.selection import SelectionController
    from m_tui.controllers.viewer import ViewerController
    from m_tui.media_runtime.size_cache import SizeCacheController
    from m_tui.media_runtime.viewport import ViewportController
    from m_tui.rendering.messages import MessagesRenderer
    from m_tui.ui.status import StatusController


@dataclass(kw_only=True, eq=False, repr=False)
class NavigationController:
    attachments: AttachmentsController = field(init=False)
    clipboard: ClipboardController
    composer: ComposerController
    composer_state: ComposerState
    conversation: ConversationController
    conversation_state: ConversationState
    downloads: DownloadsState
    history: HistoryController
    history_state: HistoryState
    inbox: InboxController
    lifecycle: LifecycleState
    message_actions: MessageActionsController
    messages: MessagesRenderer
    new_messages: NewMessagesController
    playback: PlaybackController
    resources: RuntimeResources
    scroll: ScrollController
    selection: SelectionController
    selection_state: SelectionState
    size_cache: SizeCacheController
    status: StatusController
    ui: TextualPorts
    viewer: ViewerController
    viewport: ViewportController

    def _clear_selection_on_user_composer_focus(self) -> None:
        if (
            self.lifecycle.shutting_down
            or not self.lifecycle.ui_ready
            or self.lifecycle.modal_depth
            or not self.ui._screen_stack()
        ):
            return
        if self.selection_state.message_cursor_id is not None:
            previous_cursor_id = self.selection_state.message_cursor_id
            self.selection._clear_message_selection()
            self.messages._refresh_selection_render(previous_cursor_id)

    def _handle_message_click(
        self,
        widget_key: tuple[str, str, int],
        album_index: int | None = None,
        *,
        chain: int = 1,
        click_target: str = "other",
        reply_index: int = 0,
    ) -> None:
        """Select on every click; double-click only explicit media targets."""
        # The first click of a scroll-triggering chain moves the rows under
        # the pointer; the second lands on whatever is there now and is
        # ignored so the view does not scroll twice.
        if chain > 1 and self.composer_state.reply_click_chain:
            return
        if chain == 1:
            self.composer_state.reply_click_chain = click_target == "reply"
        if self.lifecycle.shutting_down or self.lifecycle.modal_depth:
            return
        if self.conversation_state.selected_id is None:
            return
        message_id, _attachment_id, occurrence = widget_key
        if message_id not in self.selection._selectable_message_ids():
            return
        self.composer._save_draft()
        self.history._release_history_hold()
        previous_cursor_id = self.selection_state.message_cursor_id
        self.selection_state.message_cursor_thread_id = self.conversation_state.selected_id
        self.selection_state.message_cursor_id = message_id
        # Set the active album part to the clicked one.
        self.selection_state.album_cursor[message_id] = (
            album_index if album_index is not None else occurrence
        )
        self.ui.query_one("#conversation", ConversationView).focus()
        self.messages._refresh_selection_render(previous_cursor_id)
        if click_target == "reply" and chain == 1 and not self.ui.screen().get_selected_text():
            clicked = next(
                (
                    item
                    for item in self.conversation_state.current_messages
                    if str(item.id) == message_id
                ),
                None,
            )
            if clicked is not None:
                self.selection._jump_to_reply_target(clicked, album_index=reply_index)
            return
        if chain != 2:
            return
        widget = self.resources._message_widgets.get(widget_key)
        if widget is None:
            return
        kind = widget.message.attachment_kind or "file"
        if click_target == "other" and view_once_flow.photo_open_mode(widget.message):
            self.ui.run_worker(
                self.ui.view_once(self.conversation_state.selected_id, widget.message),
                name="m-tui-open-view-once",
                exclusive=False,
                exit_on_error=False,
            )
            return
        if click_target == "media" and kind in {"image", "video"}:
            self.ui.run_worker(
                self.viewer._open_selected_media(enlarge=True),
                name="m-tui-open-enlarged-media",
                exclusive=False,
                exit_on_error=False,
            )
        elif click_target == "audio-label" and kind == "audio":
            audio = self.resources._audio_player
            if audio is not None and not audio.stopped and audio.widget_key == widget_key:
                return  # an active row's icon/bar owns its mouse gestures
            self.ui.run_worker(
                self.viewer._open_selected_media(),
                name="m-tui-play-audio",
                exclusive=False,
                exit_on_error=False,
            )

    async def _handle_message_log_key(self, event: events.Key) -> None:
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or not self.ui.query_one("#conversation", ConversationView).has_focus
        ):
            return
        view = self.ui.query_one("#conversation", ConversationView)
        # PageUp/Home/ctrl+up are user upward movement.  Mark intent so the
        # resulting scroll (via _on_conversation_scroll) is treated as
        # user-caused.  When already at the top the key produces no scroll
        # event, so check near-top directly for that case only; otherwise
        # the scroll event handles it (avoids double-triggering).
        if event.key in {"pageup", "pagedown", "home", "end", "ctrl+up", "ctrl+down"}:
            if event.key in {"pageup", "home", "ctrl+up"} and view.scroll_offset.y <= 0:
                self.history._maybe_load_history_near_top()
            if event.key == "end" and self.new_messages._pending_new_message_count():
                self.new_messages._jump_to_latest()
            self.scroll._mark_user_scroll_intent()
        if event.key in _PASTE_KEYS and self.clipboard._handle_ctrl_v(event):
            return
        if self.selection_state.message_cursor_id is None:
            if event.key == "up":
                event.stop()
                event.prevent_default()
                # Up with nothing selected enters message selection; the
                # resulting scroll (if any) is checked for near-top by
                # _on_conversation_scroll.  In an empty chat there is
                # nothing to select, so check directly.
                if not self.conversation_state.current_messages:
                    self.history._maybe_load_history_near_top()
                    self.scroll._mark_user_scroll_intent(check_selection=False)
                else:
                    self.scroll._mark_user_scroll_intent(check_selection=False)
                    self.selection._select_latest_message()
            elif event.key == "down":
                # Down with nothing selected returns to the composer.
                event.stop()
                event.prevent_default()
                self.composer._save_draft()
                composer = self.ui.query_one("#composer", Input)
                if not composer.disabled:
                    composer.focus()
            return
        if event.key in {"up", "down"}:
            event.stop()
            event.prevent_default()
            self.selection._move_message_selection(-1 if event.key == "up" else 1)
            self.scroll._mark_user_scroll_intent(check_selection=False)
        elif event.key in {"left", "right"}:
            event.stop()
            event.prevent_default()
            # Left/Right seeks the selected playing/paused audio or real
            # video; otherwise it moves between parts of a selected album.
            audio = self.resources._audio_player
            inline = self.resources._inline_player
            cursor_message = self.selection._message_for_cursor()
            cache_key = (
                self.size_cache._cache_key_for(cursor_message) if cursor_message is not None else ""
            )
            delta = -5.0 if event.key == "left" else 5.0
            if (
                audio is not None
                and not audio.stopped
                and cursor_message is not None
                and audio.matches(
                    str(self.conversation_state.selected_id or ""),
                    str(cursor_message.id),
                    cache_key,
                )
            ):
                current = audio.position()
                target = max(0.0, current + delta)
                if audio.duration > 0:
                    target = min(target, audio.duration)
                audio.seek_to(target)
                self.playback._refresh_audio_row()
            elif (
                inline is not None
                and not inline.stopped
                and inline.seekable
                and cursor_message is not None
                and inline.matches(
                    str(self.conversation_state.selected_id or ""),
                    str(cursor_message.id),
                    cache_key,
                )
            ):
                inline.seek_to(inline.position() + delta)
                self.playback._refresh_inline_seek_bar(inline)
            else:
                self.selection._move_album_selection(-1 if event.key == "left" else 1)
        elif event.key == "escape":
            event.stop()
            event.prevent_default()
            audio = self.resources._audio_player
            inline = self.resources._inline_player
            active_widget = (
                self.resources._message_widgets.get(audio.widget_key)
                if audio is not None
                else inline.message_widget
                if inline is not None
                else None
            )
            if (
                active_widget is not None
                and active_widget._seek_bar is not None
                and active_widget._seek_bar.dragging
            ):
                active_widget._seek_bar.cancel_drag()
            elif audio is not None:
                # The first Esc stops only playback and preserves selection.
                self.playback._stop_audio()
            elif inline is not None:
                # The first Esc stops only playback and preserves selection.
                self.playback._stop_inline()
            else:
                self.selection._exit_message_selection()
        elif event.key == "enter":
            event.stop()
            event.prevent_default()
            self.selection._exit_message_selection()
        elif event.key == "f":
            event.stop()
            event.prevent_default()
            await self.playback._open_selected_fullscreen()
        elif (
            event.key == "c"
            and (message := self.selection._message_for_cursor()) is not None
            and not message.unsent
        ):
            self.ui.copy_to_clipboard(
                self.ui.screen().get_selected_text() or view_once_flow.display_text(message)
            )
            self.status._set_status("Copied.", tone="ok", priority=2, force=True)
        elif event.key == "r":
            event.stop()
            event.prevent_default()
            await self.message_actions._begin_reply()
        elif event.key == "e":
            event.stop()
            event.prevent_default()
            await self.message_actions._begin_reaction()
        elif event.key == "u":
            event.stop()
            event.prevent_default()
            await self.message_actions._begin_unsend()
        elif event.key == "o":
            event.stop()
            event.prevent_default()
            await self.viewer._open_selected_media()
        elif event.key == "g":
            message = self.selection._message_for_cursor()
            if message is None or message.reply_to is None:
                return
            event.stop()
            event.prevent_default()
            self.selection._jump_to_reply_target(message)

    def _restore_composer_focus(self, thread_id: str) -> None:
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.composer_state.sending
            or self.composer_state.transferring
            or self.conversation_state.selected_id != thread_id
            or self.ui._mounted_conversation() is None
        ):
            return
        self.ui.query_one("#composer", Input).focus()

    def action_back(self) -> None:
        if self.lifecycle.shutting_down or self.lifecycle.modal_depth:
            return
        if self.resources._audio_player is not None:
            self.playback._stop_audio()
            return
        if self.resources._inline_player is not None:
            self.playback._stop_inline()
            return
        if self.selection_state.message_cursor_id is not None:
            self.selection._exit_message_selection()
            return
        if self.ui.screen().has_class("searching"):
            self.inbox._leave_search_view()
            return
        composer_focused = self.ui.focused() is not None and self.ui.focused().id == "composer"
        # Only Esc from the composer clears staged items; the shortcut bar
        # shows "Esc clear" exactly then.  Any other navigation keeps them.
        if (
            composer_focused
            and self.conversation_state.selected_id is not None
            and self.resources._staging.has_items(self.conversation_state.selected_id)
        ):
            if self.composer_state.sending or self.composer_state.transferring:
                self.status._set_status(
                    "Still sending; staged items cannot be cleared now.",
                    tone="busy",
                    priority=2,
                    force=True,
                )
                return
            self.resources._staging.clear_thread(self.conversation_state.selected_id)
            self.attachments._sync_staging_strip(preserve_pin=False)
            if not self.composer_state.sending and not self.composer_state.transferring:
                self.ui.query_one("#composer", Input).focus()
            self.status._set_status(
                "Staged attachments cleared; draft preserved.", priority=2, force=True
            )
            return
        if composer_focused and self.composer_state.reply_target is not None:
            self.composer._save_draft()
            self.composer._clear_reply_target()
            if self.conversation_state.selected_id is not None:
                self.ui.query_one("#composer", Input).focus()
            self.status._set_status("Reply cancelled; draft preserved.", priority=2, force=True)
            return
        if self.conversation_state.selected_id is not None:
            self.composer._save_draft()
            # The reply target is a per-chat draft too: park it with the
            # text so reopening the chat restores both.
            self.composer_state.reply_target = None
            self.composer._update_reply_bar()
            self.selection._clear_message_selection()
            self.lifecycle.modal_generation += 1
            self.viewport._reset_media_culling(self.conversation_state.selected_id)
            self.conversation_state.selected_id = None
            self.conversation_state.open_token += 1
            self.composer_state.clipboard_generation += 1
            self.attachments._sync_staging_strip(preserve_pin=False)
            self.conversation_state.message_generation += 1
            self.history_state.history_generation += 1
            self.downloads.media_queue.clear()
            self.downloads.media_queue_thread = None
            self.history_state.history_gesture_failed = False
            self.history_state.history_pin_deferred = False
            self.composer._set_composer_value("")
            self.conversation._render_welcome()
            self.conversation._set_chat_chrome()
            self.status._set_status(
                "Inbox. Enter opens a chat; / searches.", priority=1, force=True
            )
            self.ui.query_one("#inbox", ListView).focus()
            return
        search = self.ui.query_one("#search", Input)
        if search.value:
            search.value = ""
        self.ui.query_one("#inbox", ListView).focus()
