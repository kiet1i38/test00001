from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from textual.widgets import Input

from m_tui import meta_ai
from m_tui.runtime import RuntimeResources
from m_tui.services.send import Delivery, deliver, send_staged, send_text
from m_tui.state.composer import ComposerState, Submission
from m_tui.state.conversation import ConversationState
from m_tui.state.lifecycle import LifecycleState
from m_tui.ui.ports import TextualPorts

if TYPE_CHECKING:
    from m_tui.controllers.attachments import AttachmentsController
    from m_tui.controllers.composer import ComposerController
    from m_tui.controllers.conversation import ConversationController
    from m_tui.controllers.navigation import NavigationController
    from m_tui.controllers.refresh import RefreshController
    from m_tui.services.session import SessionController
    from m_tui.ui.status import StatusController


@dataclass(kw_only=True, eq=False, repr=False)
class SendController:
    attachments: AttachmentsController
    composer: ComposerController
    composer_state: ComposerState
    conversation: ConversationController
    conversation_state: ConversationState
    lifecycle: LifecycleState
    navigation: NavigationController
    refresh: RefreshController
    resources: RuntimeResources
    session: SessionController
    status: StatusController
    ui: TextualPorts

    async def _send_current(self, *, _guard_already_set: bool = False) -> None:
        if self.lifecycle.shutting_down or self.lifecycle.modal_depth:
            return
        if self.composer_state.transferring:
            self.status._set_status(
                "A transfer is already in progress; your draft is safe.",
                tone="busy",
                priority=1,
                force=True,
            )
            return
        if (
            self.composer_state.sending or self.composer_state.send_submission_active
        ) and not _guard_already_set:
            self.status._set_status(
                "A send is already in progress; your draft is safe.",
                tone="busy",
                priority=1,
                force=True,
            )
            return
        thread_id = self.conversation_state.selected_id
        composer = self.ui.query_one("#composer", Input)
        if thread_id is None:
            self.status._set_status(
                "Open a conversation before sending.",
                tone="error",
                priority=2,
                force=True,
            )
            return
        if self.resources._staging.has_items(thread_id):
            await self._send_staged_and_text(thread_id)
            return
        text = composer.value
        if not text.strip():
            self.status._set_status(
                "Type a message before pressing Enter.",
                tone="busy",
                priority=1,
                force=True,
            )
            return

        sent = self._begin(thread_id, staged=False)
        reply_target = sent.reply
        send_generation = sent.generation
        composer.disabled = True
        self.status._set_status(
            "Sending reply... composer locked to prevent duplicate sends."
            if reply_target is not None
            else "Sending... composer locked to prevent duplicate sends.",
            tone="busy",
            priority=1,
            force=True,
        )
        try:
            result = await self._deliver_text(sent)
            if result.cancelled or not self._current(sent):
                return
            error = result.error
            if error is not None:
                if result.unconfirmed:
                    action = "Reply" if reply_target is not None else "Message"
                    self.status._set_status(
                        f"{action} delivery is unconfirmed: {self.status._exception_text(error)}. "
                        "Check the chat before pressing Enter again; draft kept.",
                        tone="error",
                        priority=2,
                        force=True,
                    )
                else:
                    action = "Reply" if reply_target is not None else "Send"
                    self.status._set_status(
                        f"{action} failed: {self.status._exception_text(error)}. Draft kept; press Enter to retry.",
                        tone="error",
                        priority=2,
                        force=True,
                    )
                return

            await self._reload(sent)
            if not self._current(sent):
                return
            self.status._set_status(
                "Reply sent." if reply_target is not None else "Message sent.",
                tone="ok",
                priority=2,
                force=True,
            )
        finally:
            if send_generation == self.composer_state.send_generation:
                self.composer_state.sending = False
                if self.lifecycle.ui_ready and not self.lifecycle.shutting_down:
                    composer.disabled = (
                        self.composer_state.transferring
                        or self.conversation_state.selected_id is None
                    )
                    if not self.lifecycle.modal_depth and (
                        self.lifecycle.focus_composer_when_idle
                        and self.conversation_state.selected_id is not None
                        or self._current(sent)
                    ):
                        composer.focus()
                    self.lifecycle.focus_composer_when_idle = False

    def _begin(self, thread_id: str, *, staged: bool) -> Submission:
        target = self.composer_state.reply_target
        if target and target[0] != thread_id:
            self.composer._clear_reply_target()
        self.composer._save_draft()
        return self.composer_state.begin_send(
            thread_id, self.conversation_state.open_token, staged=staged
        )

    def _current(self, sent: Submission) -> bool:
        return (
            not self.lifecycle.shutting_down
            and self.conversation_state.selected_id == sent.thread_id
            and self.conversation_state.open_token == sent.open_token
            and self.composer_state.send_generation == sent.generation
            and (sent.transfer is None or self.composer_state.transfer_generation == sent.transfer)
        )

    async def _deliver_text(self, sent: Submission) -> Delivery:
        result = await deliver(
            self.session,
            lambda: self._current(sent),
            lambda backend: send_text(
                backend, sent.thread_id, sent.text, sent.reply[1] if sent.reply else None
            ),
        )
        # Persistence follows the edit, even if navigation replaced the view.
        if not result.cancelled and result.error is None and self.composer_state.acknowledge(sent):
            if (
                self.lifecycle.ui_ready
                and not self.lifecycle.shutting_down
                and self.conversation_state.selected_id == sent.thread_id
                and self.composer_state.reply_target == sent.reply
                and self.ui.query_one("#composer", Input).value == sent.text
            ):
                self.composer._set_composer_value("")
                if sent.reply:
                    self.composer._clear_reply_target()
        return result

    async def _reload(self, sent: Submission) -> None:
        await self.refresh._refresh_conversations()
        if self._current(sent):
            await self.conversation._load_messages(sent.thread_id)

    async def _reload_staged(self, sent: Submission) -> None:
        # A refresh failure must not hide a partially completed transfer.
        try:
            await self._reload(sent)
        except Exception:
            pass

    async def _send_staged_and_text(self, thread_id: str) -> None:
        if any(item.view_once for item in self.resources._staging.items(thread_id)):
            conversation = self.conversation._conversation_for(thread_id)
            if conversation is None or not conversation.encrypted:
                self.status._set_status(
                    "View once works only in encrypted chats. Nothing was sent; "
                    "everything stays staged.",
                    tone="error",
                    priority=2,
                    force=True,
                )
                return
        sent = self._begin(thread_id, staged=True)
        self.conversation._set_chat_chrome()
        try:
            counts = await self._send_items(sent)
            if counts is None or not self._current(sent):
                return
            if sent.text.strip():
                self.status._set_status(
                    "Sending reply..." if sent.reply else "Sending message...",
                    tone="busy",
                    priority=1,
                    force=True,
                )
                result = await self._deliver_text(sent)
                if result.cancelled or not self._current(sent):
                    return
                if result.error is not None:
                    await self._reload_staged(sent)
                    if self._current(sent):
                        self._text_failure(sent, result)
                    return
            await self._reload_staged(sent)
            if not self._current(sent):
                return
            if sent.text.strip() and meta_ai.has_question(sent.text):
                self.refresh._schedule_meta_ai_follow_up(thread_id)
            self.status._set_status(self._summary(sent, *counts), tone="ok", priority=2, force=True)
        finally:
            self._finish_staged(sent)

    def _text_failure(self, sent: Submission, result: Delivery) -> None:
        assert result.error is not None
        action = "Reply" if sent.reply else "Message"
        detail = self.status._exception_text(result.error)
        message = (
            f"{action} delivery is unconfirmed: {detail}. Check the conversation before retrying; draft kept."
            if result.unconfirmed
            else f"{action} failed: {detail}. Draft kept; press Enter to retry."
        )
        self.status._set_status(message, tone="error", priority=2, force=True)

    async def _send_items(self, sent: Submission) -> tuple[int, int] | None:
        thread_id = sent.thread_id
        sent_attachments = sent_view_once = 0
        while self.resources._staging.has_items(thread_id):
            if not self._current(sent):
                return None
            item = self.resources._staging.items(thread_id)[0]
            if item.view_once:
                kind = "video" if item.view_once_kind == "video" else "photo"
                self.status._set_status(
                    f"Sending view-once {kind}... composer locked to prevent duplicate sends.",
                    tone="busy",
                    priority=1,
                    force=True,
                )
            else:
                self.status._set_status(
                    f"Sending {item.display_name}... composer locked to prevent duplicate sends.",
                    tone="busy",
                    priority=1,
                    force=True,
                )
            result = await deliver(
                self.session,
                lambda: self._current(sent),
                lambda backend: send_staged(backend, thread_id, item),
            )
            if result.cancelled:
                return
            exc = result.error
            if exc is None or result.unconfirmed:
                self.resources._staging.remove_item(thread_id, item.item_id)
            if not self._current(sent):
                return
            if exc is not None:
                if self.lifecycle.shutting_down:
                    return
                unconfirmed = result.unconfirmed
                if unconfirmed:
                    if self.conversation_state.selected_id == thread_id:
                        self.attachments._sync_staging_strip(preserve_pin=False)
                    status_msg = (
                        f"Delivery of {item.display_name} is unconfirmed: "
                        f"{self.status._exception_text(exc)}. Removed from staging to avoid "
                        f"duplicate send; check the conversation before retrying. "
                        f"Remaining items and draft kept."
                    )
                else:
                    status_msg = (
                        f"Send failed for {item.display_name}: "
                        f"{self.status._exception_text(exc)}. Remaining items and draft kept; "
                        f"no automatic retry was attempted."
                    )
                if sent_attachments > 0:
                    await self._reload_staged(sent)
                    if not self._current(sent):
                        return
                self.status._set_status(status_msg, tone="error", priority=2, force=True)
                return
            sent_attachments += 1
            if item.view_once:
                sent_view_once += 1
            if self.conversation_state.selected_id == thread_id:
                self.attachments._sync_staging_strip(preserve_pin=False)
        return sent_attachments, sent_view_once

    @staticmethod
    def _summary(sent: Submission, sent_attachments: int, sent_view_once: int) -> str:
        has_text, reply_target = bool(sent.text.strip()), sent.reply
        if has_text and reply_target is not None:
            ok_msg = "Attachments and reply sent."
        elif has_text:
            ok_msg = "Attachments and message sent."
        elif reply_target is not None:
            # Attachments never carry the reply; say so, because the
            # armed target stays visible for the text that follows.
            if sent_attachments == 1:
                ok_msg = "Attachment sent; the reply still waits for text."
            else:
                ok_msg = f"{sent_attachments} attachments sent; the reply still waits for text."
        elif sent_attachments == 1:
            ok_msg = "Attachment sent."
        else:
            ok_msg = f"{sent_attachments} attachments sent."
        if sent_view_once:
            if sent_view_once == sent_attachments and not has_text:
                ok_msg = (
                    "View-once attachment sent."
                    if sent_attachments == 1
                    else f"{sent_attachments} view-once attachments sent."
                )
            else:
                ok_msg = ok_msg.removesuffix(".") + f" ({sent_view_once} view-once)."
        return ok_msg

    def _finish_staged(self, sent: Submission) -> None:
        send_gen, transfer_gen = sent.generation, sent.transfer
        if send_gen == self.composer_state.send_generation:
            self.composer_state.sending = False
        if transfer_gen == self.composer_state.transfer_generation:
            self.composer_state.transferring = False
        if (
            self.lifecycle.ui_ready
            and not self.lifecycle.shutting_down
            and send_gen == self.composer_state.send_generation
            and transfer_gen == self.composer_state.transfer_generation
        ):
            self.conversation._set_chat_chrome()
            if self._current(sent):
                self.attachments._sync_staging_strip(preserve_pin=False)
            if not self.lifecycle.modal_depth and (
                (
                    self.lifecycle.focus_composer_when_idle
                    and self.conversation_state.selected_id is not None
                )
                or self._current(sent)
            ):
                self.ui.query_one("#composer", Input).focus()
            self.lifecycle.focus_composer_when_idle = False

    async def _send_attachment(self, thread_id: str, path: str, *, image: bool) -> None:
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.conversation_state.selected_id != thread_id
            or self.composer_state.sending
            or self.composer_state.transferring
        ):
            return
        open_token = self.conversation_state.open_token
        label = "Image" if image else "File"
        self.composer_state.transfer_generation += 1
        generation = self.composer_state.transfer_generation
        self.composer_state.transferring = True
        self.conversation._set_chat_chrome()
        self.status._set_status(
            f"Sending {label.lower()}... composer locked to prevent duplicate sends.",
            tone="busy",
            priority=1,
            force=True,
        )

        def current() -> bool:
            return (
                not self.lifecycle.shutting_down
                and self.conversation_state.selected_id == thread_id
                and self.conversation_state.open_token == open_token
                and generation == self.composer_state.transfer_generation
            )

        try:
            result = await deliver(
                self.session,
                current,
                lambda backend: backend.send_attachment(thread_id, path, image=image),
            )
            if result.cancelled or not current():
                return
            error = result.error
            if error is not None:
                self.status._set_status(
                    f"{label} send failed: {self.status._exception_text(error)}. Draft kept.",
                    tone="error",
                    priority=2,
                    force=True,
                )
                return

            await self.refresh._refresh_conversations()
            if not current():
                return
            await self.conversation._load_messages(thread_id)
            if not current():
                return
            self.status._set_status(
                f"{label} sent; draft preserved.", tone="ok", priority=2, force=True
            )
        finally:
            if generation == self.composer_state.transfer_generation:
                self.composer_state.transferring = False
                if self.lifecycle.ui_ready and not self.lifecycle.shutting_down:
                    self.conversation._set_chat_chrome()
                    if current():
                        self.ui.call_after_refresh(
                            self.navigation._restore_composer_focus, thread_id
                        )
                    elif self.lifecycle.focus_composer_when_idle:
                        self.lifecycle.focus_composer_when_idle = False
                        selected = self.conversation_state.selected_id
                        if selected is not None:
                            self.navigation._restore_composer_focus(selected)
