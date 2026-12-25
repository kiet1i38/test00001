from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from textual.screen import ModalScreen
from textual.widgets import Input

from m_tui.actions import ConfirmUnsendDialog, EmojiPicker
from m_tui.media_group import _is_generated_caption
from m_tui.models import Message, ReplyTo
from m_tui.rendering.labels import _kind_label
from m_tui.runtime import RuntimeResources
from m_tui.state.composer import ComposerState
from m_tui.state.conversation import ConversationState
from m_tui.state.lifecycle import LifecycleState
from m_tui.state.playback import PlaybackState
from m_tui.state.selection import SelectionState
from m_tui.ui.ports import TextualPorts
from m_tui.ui.widgets.conversation import ConversationView

if TYPE_CHECKING:
    from m_tui.controllers.composer import ComposerController
    from m_tui.controllers.conversation import ConversationController
    from m_tui.controllers.navigation import NavigationController
    from m_tui.controllers.playback import PlaybackController
    from m_tui.controllers.refresh import RefreshController
    from m_tui.controllers.selection import SelectionController
    from m_tui.media_runtime.queue import QueueController
    from m_tui.media_runtime.viewport import ViewportController
    from m_tui.rendering.messages import MessagesRenderer
    from m_tui.services.session import SessionController
    from m_tui.ui.status import StatusController


@dataclass(kw_only=True, eq=False, repr=False)
class MessageActionsController:
    composer: ComposerController
    composer_state: ComposerState
    conversation: ConversationController
    conversation_state: ConversationState
    lifecycle: LifecycleState
    messages: MessagesRenderer
    navigation: NavigationController = field(init=False)
    playback: PlaybackController
    playback_state: PlaybackState
    queue: QueueController
    refresh: RefreshController
    resources: RuntimeResources
    selection: SelectionController
    selection_state: SelectionState
    session: SessionController
    status: StatusController
    ui: TextualPorts
    viewport: ViewportController

    def _action_message(self, action: str) -> tuple[str, str, Message] | None:
        thread_id = self.conversation_state.selected_id
        message = self.selection._message_for_cursor()
        if thread_id is None or self.selection_state.message_cursor_id is None or message is None:
            self.status._set_status(
                f"Select a message before using {action}.",
                tone="error",
                priority=2,
                force=True,
            )
            return None
        if self.composer_state.sending or self.composer_state.transferring:
            self.status._set_status(
                "Another action is already in progress; your draft is safe.",
                tone="busy",
                priority=1,
                force=True,
            )
            return None
        if message.unsent:
            self.status._set_status(
                "Unsent messages are not actionable.",
                tone="busy",
                priority=1,
                force=True,
            )
            return None
        return thread_id, str(message.id), message

    def _restore_action_focus(self, thread_id: str, message_id: str) -> None:
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.composer_state.sending
            or self.composer_state.transferring
            or self.conversation_state.selected_id != thread_id
            or self.ui._mounted_conversation() is None
        ):
            return
        if (
            self.selection_state.message_cursor_thread_id == thread_id
            and self.selection_state.message_cursor_id == message_id
            and self.selection._message_for_cursor() is not None
        ):
            self.ui.query_one("#conversation", ConversationView).focus()
        else:
            self.ui.query_one("#composer", Input).focus()

    def _action_thread(self, action: str) -> str | None:
        if self.lifecycle.shutting_down or self.lifecycle.modal_depth:
            return None
        thread_id = self.conversation_state.selected_id
        if thread_id is None:
            self.status._set_status(
                f"Open a conversation before using {action}.",
                tone="error",
                priority=2,
                force=True,
            )
            return None
        if self.composer_state.sending or self.composer_state.transferring:
            self.status._set_status(
                "A send or transfer is already in progress; your draft is safe.",
                tone="busy",
                priority=1,
                force=True,
            )
            return None
        return thread_id

    async def _push_modal(
        self,
        screen: ModalScreen,
        thread_id: str,
        callback: Callable[[object], Awaitable[None]],
    ) -> None:
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.conversation_state.selected_id != thread_id
        ):
            return
        self.composer._save_draft()
        player = self.resources._inline_player
        self.playback_state.inline_resume_after_modal = player is not None and not player.paused
        if player is not None:
            player.pause()
        self.lifecycle.modal_generation += 1
        generation = self.lifecycle.modal_generation
        self.lifecycle.modal_depth += 1

        async def closed(result: object) -> None:
            self.lifecycle.modal_depth = max(0, self.lifecycle.modal_depth - 1)
            if self.lifecycle.shutting_down:
                return
            if (
                generation == self.lifecycle.modal_generation
                and self.conversation_state.selected_id == thread_id
            ):
                await callback(result)
            if (
                not self.lifecycle.shutting_down
                and not self.lifecycle.modal_depth
                and not self.conversation_state.loading_messages
                and self.conversation_state.selected_id is not None
                and self.conversation_state.rendered_thread_id
                != self.conversation_state.selected_id
            ):
                await self.conversation._load_messages(
                    self.conversation_state.selected_id, preserve_scroll=True
                )
            if (
                not self.lifecycle.shutting_down
                and not self.lifecycle.modal_depth
                and self.conversation_state.selected_id is not None
                and self.ui.focused() is None
                and self.ui._mounted_conversation() is not None
            ):
                if self.selection_state.message_cursor_id is not None:
                    self.ui.query_one("#conversation", ConversationView).focus()
                else:
                    self.ui.query_one("#composer", Input).focus()
            pending_resize = self.resources._inline_pending_resize
            self.resources._inline_pending_resize = None
            if (
                not self.lifecycle.shutting_down
                and not self.lifecycle.modal_depth
                and pending_resize is not None
            ):
                self.playback_state.inline_resume_after_modal = False
                self.playback._restart_inline_after_resize(*pending_resize)
            elif (
                not self.lifecycle.shutting_down
                and not self.lifecycle.modal_depth
                and self.playback_state.inline_resume_after_modal
            ):
                player = self.resources._inline_player
                if player is not None and player.thread_id == thread_id:
                    player.resume()
            self.playback_state.inline_resume_after_modal = False
            # Resume a paused media queue when the modal closes.
            self.queue._resume_media_queue()
            self.viewport._schedule_media_cull()

        await self.ui.push_screen(screen, closed)

    async def action_emoji(self) -> None:
        thread_id = self._action_thread("F2 emoji")
        if thread_id is None:
            return
        composer = self.ui.query_one("#composer", Input)
        cursor_position = composer.cursor_position
        await self._push_modal(
            EmojiPicker(),
            thread_id,
            lambda result: self._emoji_closed(thread_id, cursor_position, result),
        )

    async def _emoji_closed(
        self,
        thread_id: str,
        cursor_position: int,
        result: str | None,
    ) -> None:
        composer = self.ui.query_one("#composer", Input)
        if result is None:
            self.status._set_status(
                "Emoji cancelled; draft kept.", tone="info", priority=2, force=True
            )
        else:
            composer.cursor_position = min(cursor_position, len(composer.value))
            composer.insert_text_at_cursor(result)
            self.composer._save_draft()
            self.status._set_status(
                "Emoji inserted at the cursor; draft preserved.",
                tone="ok",
                priority=2,
                force=True,
            )
        self.ui.call_after_refresh(self.navigation._restore_composer_focus, thread_id)

    async def _begin_reply(self) -> None:
        captured = self._action_message("reply")
        if captured is None:
            return
        thread_id, message_id, message = captured
        preview = message.text
        if not preview or _is_generated_caption(preview, message.attachment_kind or "file"):
            if message.attachment_id:
                preview = _kind_label(message.attachment_kind or "file")
            else:
                preview = "Unavailable message"
        self.composer._save_draft()
        self.composer_state.reply_target = (
            thread_id,
            message_id,
            ReplyTo(sender=str(message.sender), text=preview[:120], id=message_id),
        )
        self.selection._clear_message_selection()
        self.messages._refresh_message_render()
        self.composer._update_reply_bar()
        self.ui.query_one("#composer", Input).focus()
        self.status._set_status(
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
            self.status._set_status("Reaction cancelled; draft preserved.", priority=2, force=True)
            self.ui.call_after_refresh(self._restore_action_focus, thread_id, message_id)
            return
        await self._perform_message_action(thread_id, message_id, "react", result)

    async def _begin_unsend(self) -> None:
        captured = self._action_message("unsend")
        if captured is None:
            return
        thread_id, message_id, message = captured
        if not message.from_me and message.sender != "You":
            self.status._set_status(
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
            self.status._set_status(
                "Unsend cancelled; message and draft preserved.",
                priority=2,
                force=True,
            )
            self.ui.call_after_refresh(self._restore_action_focus, thread_id, message_id)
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
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.conversation_state.selected_id != thread_id
            or self.composer_state.sending
            or self.composer_state.transferring
        ):
            return
        label = "Reaction" if operation == "react" else "Unsend"
        self.composer_state.send_generation += 1
        generation = self.composer_state.send_generation
        self.composer_state.sending = True
        self.conversation._set_chat_chrome()
        self.status._set_status(
            f"{label} in progress... composer locked to prevent duplicate actions.",
            tone="busy",
            priority=1,
            force=True,
        )
        error: Exception | None = None
        try:
            try:
                async with self.session.lock:
                    if self.lifecycle.shutting_down:
                        return
                    await self.session._ensure_started_locked()
                    if operation == "react":
                        await self.session.backend.react(thread_id, message_id, emoji)
                    else:
                        await self.session.backend.unsend(thread_id, message_id)
            except Exception as exc:
                error = exc

            if self.lifecycle.shutting_down:
                return
            if error is not None:
                self.status._set_status(
                    f"{label} failed: {self.status._exception_text(error)}. "
                    "Draft kept; no automatic retry was attempted.",
                    tone="error",
                    priority=2,
                    force=True,
                )
                return

            await self.refresh._refresh_conversations()
            if (
                self.conversation_state.selected_id == thread_id
                and not self.lifecycle.shutting_down
            ):
                await self.conversation._load_messages(thread_id, preserve_scroll=True)
            self.status._set_status(
                "Reaction updated." if operation == "react" else "Message unsent.",
                tone="ok",
                priority=2,
                force=True,
            )
        finally:
            if generation == self.composer_state.send_generation:
                self.composer_state.sending = False
                if self.lifecycle.ui_ready and not self.lifecycle.shutting_down:
                    self.conversation._set_chat_chrome()
                    self.ui.call_after_refresh(self._restore_action_focus, thread_id, message_id)
