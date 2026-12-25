from __future__ import annotations

from typing import TYPE_CHECKING

from rich.text import Text
from textual import events
from textual._time import get_time
from textual.widgets import Input, Static

from m_tui import meta_ai
from m_tui import view_once as view_once_flow
from m_tui.models import Message, ReplyTo
from m_tui.reply_text import quote_text, reply_quote_rows
from m_tui.runtime import RuntimeResources
from m_tui.state.composer import ComposerState
from m_tui.state.conversation import ConversationState
from m_tui.state.lifecycle import LifecycleState
from m_tui.state.thumbnails import ThumbnailsState
from m_tui.ui.ports import TextualPorts
from m_tui.ui.widgets.inputs import ComposerInput

if TYPE_CHECKING:
    from m_tui.controllers.attachments import AttachmentsController
    from m_tui.controllers.conversation import ConversationController
    from m_tui.controllers.inbox import InboxController
    from m_tui.controllers.send import SendController
    from m_tui.ui.status import StatusController


class ComposerController:
    attachments: AttachmentsController
    composer_state: ComposerState
    conversation: ConversationController
    conversation_state: ConversationState
    inbox: InboxController
    lifecycle: LifecycleState
    resources: RuntimeResources
    send: SendController
    status: StatusController
    thumbnails: ThumbnailsState
    ui: TextualPorts

    def _meta_ai_composer_hint(self) -> str:
        """The Meta AI hint for the composer, while the composer has the focus."""
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.conversation_state.selected_id is None
            or not isinstance(self.ui.focused(), ComposerInput)
        ):
            return ""
        return meta_ai.composer_hint(self.ui.query_one("#composer", Input).value)

    def _refresh_meta_ai_hint(self) -> None:
        """Re-render the shortcuts bar only when its Meta AI hint changed."""
        if self._meta_ai_composer_hint() == self.composer_state.meta_ai_hint_state:
            return
        self.status._update_shortcuts()

    def _handle_composer_empty_backspace(self, event: events.Key) -> bool:
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.composer_state.sending
            or self.composer_state.transferring
            or self.conversation_state.selected_id is None
        ):
            return False
        removed = self.resources._staging.pop_last(self.conversation_state.selected_id)
        if removed is None:
            return False
        event.stop()
        event.prevent_default()
        self.attachments._sync_staging_strip(preserve_pin=False)
        self.status._set_status(
            f"Removed {removed.display_name} from staging.",
            priority=1,
            force=True,
        )
        return True

    def _handle_composer_tab(self, event: events.Key) -> bool:
        """Tab completes a leading ``@Meta AI`` mention; it never sends."""
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.composer_state.sending
            or self.composer_state.transferring
            or self.conversation_state.selected_id is None
        ):
            return False
        composer = self.ui.query_one("#composer", Input)
        if composer.disabled:
            return False
        completed = meta_ai.completion(composer.value)
        if not completed:
            return False
        event.stop()
        event.prevent_default()
        self._set_composer_value(completed)
        composer.cursor_position = len(completed)
        self.composer_state.drafts[self.conversation_state.selected_id] = completed
        self._refresh_meta_ai_hint()
        return True

    def _save_draft(self) -> None:
        """Park the open chat's draft text, cursor and reply target."""
        if not self.lifecycle.ui_ready or self.conversation_state.selected_id is None:
            return
        composer = self.ui.query_one("#composer", Input)
        value = composer.value
        if value:
            self.composer_state.drafts[self.conversation_state.selected_id] = value
            self.composer_state.draft_cursors[self.conversation_state.selected_id] = (
                composer.cursor_position
            )
        else:
            self.composer_state.drafts.pop(self.conversation_state.selected_id, None)
            self.composer_state.draft_cursors.pop(self.conversation_state.selected_id, None)
        if (
            self.composer_state.reply_target is not None
            and self.composer_state.reply_target[0] == self.conversation_state.selected_id
        ):
            self.composer_state.reply_drafts[self.conversation_state.selected_id] = (
                self.composer_state.reply_target
            )
        else:
            self.composer_state.reply_drafts.pop(self.conversation_state.selected_id, None)

    def _set_composer_value(self, value: str) -> None:
        composer = self.ui.query_one("#composer", Input)
        if composer.value == value:
            return
        self.composer_state.pending_composer_values.append(value)
        composer.value = value

    def _reply_quote_text(self, reply_to: ReplyTo, prefix: str = "Reply to") -> str:
        """The one place that builds reply quote text: 'prefix sender: rows'."""
        sender = str(reply_to.sender)
        targets = self.thumbnails.reply_targets.get(str(reply_to.id)) if reply_to.id else None
        if not targets:
            # Not loaded (or an old payload without an id): the stored preview.
            rows = reply_quote_rows(str(reply_to.text), sender=sender)
            return quote_text(prefix, sender, rows)
        target = targets[0]
        if sender == "Unknown":
            sender = str(target.sender)
        kinds = tuple(str(item.attachment_kind or "file") for item in targets if item.attachment_id)
        rows = reply_quote_rows(
            view_once_flow.display_text(target),
            sender=sender,
            kinds=kinds,
            complete=True,
            unsent=any(item.unsent for item in targets),
        )
        return quote_text(prefix, sender, rows)

    def _update_reply_bar(self) -> None:
        if not self.lifecycle.ui_ready:
            return
        bar = self.ui.query_one("#reply-bar", Static)
        target = self.composer_state.reply_target
        if target is None:
            bar.set_class(False, "visible")
            self.inbox._update_static_text(bar, Text(""))
        else:
            _, _, reply_to = target
            bar.set_class(True, "visible")
            self.inbox._update_static_text(
                bar,
                Text(self._reply_quote_text(reply_to, "Replying to")),
            )
        self.status._update_shortcuts()

    def _clear_reply_target(self) -> None:
        self.composer_state.reply_target = None
        if self.conversation_state.selected_id is not None:
            self.composer_state.reply_drafts.pop(self.conversation_state.selected_id, None)
        self._update_reply_bar()

    def _restore_reply_draft(self) -> None:
        """Bring back the open chat's saved reply target after a switch."""
        thread_id = self.conversation_state.selected_id
        self.composer_state.reply_target = (
            self.composer_state.reply_drafts.get(thread_id) if thread_id is not None else None
        )
        self._update_reply_bar()

    def _validate_reply_target(self, thread_id: str, messages: list[Message]) -> None:
        """Drop a reply target whose message was unsent in the meantime."""
        target = self.composer_state.reply_target
        if target is None or target[0] != thread_id:
            return
        message_id = target[1]
        if not any(message.id == message_id and message.unsent for message in messages):
            return
        self.composer_state.reply_target = None
        self.composer_state.reply_drafts.pop(thread_id, None)
        self._update_reply_bar()
        self.status._set_status(
            "The message was unsent; the reply target was dropped. Draft kept.",
            priority=2,
            force=True,
        )

    async def _send_submission(self, thread_id: str | None) -> None:
        """Run one composer submission without blocking the message pump."""
        generation = self.composer_state.send_generation
        try:
            await self.send._send_current(_guard_already_set=True)
        finally:
            if generation == self.composer_state.send_generation:
                self.composer_state.sending = False
                if self.lifecycle.ui_ready and not self.lifecycle.shutting_down:
                    self.conversation._set_chat_chrome()
                    if not self.lifecycle.modal_depth and (
                        self.lifecycle.focus_composer_when_idle
                        and self.conversation_state.selected_id is not None
                        or self.conversation_state.selected_id == thread_id
                    ):
                        self.ui.query_one("#composer", Input).focus()
                    self.lifecycle.focus_composer_when_idle = False
            # Textual timestamps events with its own clock. On Python 3.12
            # for Windows, monotonic() can have a different origin.
            self.composer_state.send_submission_finished_at = get_time()
            # Keys and submits already queued ahead of this callback are old.
            self.ui.call_later(self._release_send_submission)

    def _release_send_submission(self) -> None:
        self.composer_state.send_submission_active = False

    def _handle_composer_enter_key(self, event: events.Key) -> bool:
        """Drop active sends and key events queued before the last finish."""
        if not (
            self.composer_state.send_submission_active
            or self.composer_state.sending
            or self.composer_state.transferring
            or event.time < self.composer_state.send_submission_finished_at
        ):
            return False
        event.stop()
        event.prevent_default()
        return True
