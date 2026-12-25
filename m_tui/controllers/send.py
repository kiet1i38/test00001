from __future__ import annotations

from typing import TYPE_CHECKING

from textual.widgets import Input

from m_tui import meta_ai
from m_tui.runtime import RuntimeResources
from m_tui.services.send import deliver, send_staged, send_text
from m_tui.state.composer import ComposerState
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
        open_token = self.conversation_state.open_token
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

        reply_target = self.composer_state.reply_target
        if reply_target is not None and reply_target[0] != thread_id:
            self.composer._clear_reply_target()
            reply_target = None
        self.composer._save_draft()
        self.composer_state.send_generation += 1
        send_generation = self.composer_state.send_generation
        self.composer_state.sending = True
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
            result = await deliver(
                self.session,
                lambda: (
                    not self.lifecycle.shutting_down
                    and self.conversation_state.selected_id == thread_id
                    and self.conversation_state.open_token == open_token
                    and send_generation == self.composer_state.send_generation
                ),
                lambda backend: send_text(
                    backend, thread_id, text, reply_target[1] if reply_target else None
                ),
            )
            if result.cancelled or self.conversation_state.open_token != open_token:
                return
            error = result.error

            if self.lifecycle.shutting_down:
                return
            if error is not None:
                if self.composer_state.drafts.get(thread_id) in (None, "", text):
                    self.composer_state.drafts[thread_id] = text
                if self.conversation_state.selected_id == thread_id and not composer.value:
                    self.composer._set_composer_value(text)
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

            if reply_target is not None and self.composer_state.reply_target == reply_target:
                self.composer._clear_reply_target()
            if self.composer_state.drafts.get(thread_id) == text:
                self.composer_state.drafts.pop(thread_id, None)
            if self.conversation_state.selected_id == thread_id and composer.value == text:
                self.composer._set_composer_value("")
                self.composer_state.drafts.pop(thread_id, None)
            await self.refresh._refresh_conversations()
            if (
                self.conversation_state.selected_id == thread_id
                and not self.lifecycle.shutting_down
            ):
                await self.conversation._load_messages(thread_id)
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
                        or self.conversation_state.selected_id == thread_id
                    ):
                        composer.focus()
                    self.lifecycle.focus_composer_when_idle = False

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
        open_token = self.conversation_state.open_token
        composer = self.ui.query_one("#composer", Input)
        text = composer.value
        has_text = bool(text.strip())
        reply_target = self.composer_state.reply_target
        if reply_target is not None and reply_target[0] != thread_id:
            self.composer._clear_reply_target()
            reply_target = None
        self.composer._save_draft()
        self.composer_state.send_generation += 1
        send_gen = self.composer_state.send_generation
        self.composer_state.transfer_generation += 1
        transfer_gen = self.composer_state.transfer_generation
        self.composer_state.sending = True
        self.composer_state.transferring = True
        self.conversation._set_chat_chrome()
        sent_attachments = 0
        sent_view_once = 0
        try:
            while self.resources._staging.has_items(thread_id):
                if (
                    self.lifecycle.shutting_down
                    or self.conversation_state.selected_id != thread_id
                    or self.conversation_state.open_token != open_token
                ):
                    return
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
                    lambda: (
                        not self.lifecycle.shutting_down
                        and self.conversation_state.selected_id == thread_id
                        and self.conversation_state.open_token == open_token
                        and send_gen == self.composer_state.send_generation
                        and transfer_gen == self.composer_state.transfer_generation
                    ),
                    lambda backend: send_staged(backend, thread_id, item),
                )
                if result.cancelled:
                    return
                exc = result.error
                if exc is None or result.unconfirmed:
                    self.resources._staging.remove_item(thread_id, item.item_id)
                if open_token != self.conversation_state.open_token:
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
                        try:
                            await self.refresh._refresh_conversations()
                            if (
                                self.conversation_state.selected_id == thread_id
                                and not self.lifecycle.shutting_down
                            ):
                                await self.conversation._load_messages(thread_id)
                        except Exception:
                            pass
                    self.status._set_status(status_msg, tone="error", priority=2, force=True)
                    return
                sent_attachments += 1
                if item.view_once:
                    sent_view_once += 1
                if self.conversation_state.selected_id == thread_id:
                    self.attachments._sync_staging_strip(preserve_pin=False)
            if has_text:
                if (
                    self.lifecycle.shutting_down
                    or self.conversation_state.selected_id != thread_id
                    or self.conversation_state.open_token != open_token
                ):
                    return
                self.status._set_status(
                    "Sending reply..." if reply_target is not None else "Sending message...",
                    tone="busy",
                    priority=1,
                    force=True,
                )
                result = await deliver(
                    self.session,
                    lambda: (
                        not self.lifecycle.shutting_down
                        and self.conversation_state.selected_id == thread_id
                        and self.conversation_state.open_token == open_token
                        and send_gen == self.composer_state.send_generation
                        and transfer_gen == self.composer_state.transfer_generation
                    ),
                    lambda backend: send_text(
                        backend, thread_id, text, reply_target[1] if reply_target else None
                    ),
                )
                if result.cancelled or open_token != self.conversation_state.open_token:
                    return
                exc = result.error
                if exc is not None:
                    if self.lifecycle.shutting_down:
                        return
                    if self.composer_state.drafts.get(thread_id) in (None, "", text):
                        self.composer_state.drafts[thread_id] = text
                    if self.conversation_state.selected_id == thread_id and not composer.value:
                        self.composer._set_composer_value(text)
                    try:
                        await self.refresh._refresh_conversations()
                        if (
                            self.conversation_state.selected_id == thread_id
                            and not self.lifecycle.shutting_down
                        ):
                            await self.conversation._load_messages(thread_id)
                    except Exception:
                        pass
                    action = "Reply" if reply_target is not None else "Message"
                    if result.unconfirmed:
                        self.status._set_status(
                            f"{action} delivery is unconfirmed: {self.status._exception_text(exc)}. "
                            f"Check the conversation before retrying; draft kept.",
                            tone="error",
                            priority=2,
                            force=True,
                        )
                    else:
                        self.status._set_status(
                            f"{action} failed: {self.status._exception_text(exc)}. "
                            f"Draft kept; press Enter to retry.",
                            tone="error",
                            priority=2,
                            force=True,
                        )
                    return
                if reply_target is not None and self.composer_state.reply_target == reply_target:
                    self.composer._clear_reply_target()
                if self.composer_state.drafts.get(thread_id) == text:
                    self.composer_state.drafts.pop(thread_id, None)
                if self.conversation_state.selected_id == thread_id and composer.value == text:
                    self.composer._set_composer_value("")
                    self.composer_state.drafts.pop(thread_id, None)
            if (
                not self.lifecycle.shutting_down
                and self.conversation_state.selected_id == thread_id
            ):
                try:
                    await self.refresh._refresh_conversations()
                    await self.conversation._load_messages(thread_id)
                except Exception:
                    pass
                if has_text and meta_ai.has_question(text):
                    self.refresh._schedule_meta_ai_follow_up(thread_id)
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
            self.status._set_status(ok_msg, tone="ok", priority=2, force=True)
        finally:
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
                if self.conversation_state.selected_id == thread_id:
                    self.attachments._sync_staging_strip(preserve_pin=False)
                if not self.lifecycle.modal_depth and (
                    (
                        self.lifecycle.focus_composer_when_idle
                        and self.conversation_state.selected_id is not None
                    )
                    or self.conversation_state.selected_id == thread_id
                ):
                    composer.focus()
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
        try:
            result = await deliver(
                self.session,
                lambda: (
                    not self.lifecycle.shutting_down
                    and self.conversation_state.selected_id == thread_id
                    and self.conversation_state.open_token == open_token
                    and generation == self.composer_state.transfer_generation
                ),
                lambda backend: backend.send_attachment(thread_id, path, image=image),
            )
            if result.cancelled or self.conversation_state.open_token != open_token:
                return
            error = result.error

            if (
                self.lifecycle.shutting_down
                or generation != self.composer_state.transfer_generation
                or self.conversation_state.selected_id != thread_id
            ):
                return
            if error is not None:
                self.status._set_status(
                    f"{label} send failed: {self.status._exception_text(error)}. Draft kept.",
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
                await self.conversation._load_messages(thread_id)
            self.status._set_status(
                f"{label} sent; draft preserved.", tone="ok", priority=2, force=True
            )
        finally:
            if generation == self.composer_state.transfer_generation:
                self.composer_state.transferring = False
                if self.lifecycle.ui_ready and not self.lifecycle.shutting_down:
                    self.conversation._set_chat_chrome()
                    self.ui.call_after_refresh(self.navigation._restore_composer_focus, thread_id)
