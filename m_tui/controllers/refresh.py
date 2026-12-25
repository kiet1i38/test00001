from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from textual.widgets import Static

from m_tui.models import Conversation
from m_tui.runtime import RuntimeResources
from m_tui.services.refresh import conversations as read_conversations
from m_tui.state.composer import ComposerState
from m_tui.state.conversation import ConversationState
from m_tui.state.history import HistoryState
from m_tui.state.lifecycle import LifecycleState
from m_tui.state.selection import SelectionState
from m_tui.ui.ports import TextualPorts
from m_tui.ui.widgets.conversation import ConversationView

if TYPE_CHECKING:
    from m_tui.controllers.attachments import AttachmentsController
    from m_tui.controllers.composer import ComposerController
    from m_tui.controllers.conversation import ConversationController
    from m_tui.controllers.inbox import InboxController
    from m_tui.services.session import SessionController
    from m_tui.ui.status import StatusController


@dataclass(kw_only=True, eq=False, repr=False)
class RefreshController:
    attachments: AttachmentsController = field(init=False)
    composer: ComposerController
    composer_state: ComposerState
    conversation: ConversationController
    conversation_state: ConversationState
    history_state: HistoryState
    inbox: InboxController
    lifecycle: LifecycleState
    resources: RuntimeResources
    selection_state: SelectionState
    session: SessionController
    status: StatusController
    ui: TextualPorts

    async def _first_refresh(self) -> None:
        """First conversation refresh, off the mount path.

        Starts the polling timer only after it finishes, so a poll can never
        run in parallel with or before the first refresh.
        """
        try:
            await self._refresh_conversations(manual=True, connecting=True)
        finally:
            self.lifecycle.first_refresh_running = False
        if not self.lifecycle.shutting_down and self.resources._refresh_timer is None:
            self.resources._refresh_timer = self.ui.set_interval(
                self.ui.AUTO_REFRESH_SECONDS(),
                self._refresh_tick,
            )

    async def _refresh_conversations(
        self, *, manual: bool = False, connecting: bool = False
    ) -> bool:
        if self.lifecycle.shutting_down or self.lifecycle.modal_depth:
            return False
        self.conversation_state.conversation_generation += 1
        generation = self.conversation_state.conversation_generation
        self.lifecycle.refreshing = True
        if connecting or manual:
            self.status._set_status(
                "Connecting..." if connecting else "Refreshing conversations...",
                tone="busy",
                priority=0,
                force=manual,
            )
        conversations: list[Conversation] | None = None
        error: Exception | None = None
        try:
            snapshot = await read_conversations(
                self.session,
                lambda: (
                    not self.lifecycle.shutting_down
                    and not self.lifecycle.modal_depth
                    and generation == self.conversation_state.conversation_generation
                ),
            )
            conversations, error = snapshot.items, snapshot.error
            if conversations is None and error is None:
                return False
        finally:
            if generation == self.conversation_state.conversation_generation:
                self.lifecycle.refreshing = False

        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or generation != self.conversation_state.conversation_generation
        ):
            return False
        if error is not None:
            self.lifecycle.last_refresh_failed = True
            self.status._set_status(
                f"Refresh failed: {self.status._exception_text(error)}. Press Ctrl+r to retry.",
                tone="error",
                priority=2,
                force=manual,
            )
            return False

        updated = list(conversations or [])
        changed = updated != self.conversation_state.conversations
        recovered = self.lifecycle.last_refresh_failed
        self.lifecycle.last_refresh_failed = False
        if not changed and not manual and not recovered:
            return True
        if changed:
            self.lifecycle.last_activity_at = time.monotonic()
            self.lifecycle.idle_poll_skip = 0
        was_encrypted = self.attachments._view_once_chat_encrypted()
        self.conversation_state.conversations = updated
        self.composer._save_draft()
        if changed:
            await self.inbox._rebuild_inbox()
            self.conversation._set_chat_chrome()
        if self.attachments._view_once_chat_encrypted() != was_encrypted:
            # The staged chips offer the view-once label only in an
            # encrypted chat, so the strip follows the flag.
            self.attachments._sync_staging_strip(preserve_pin=False)
        # A refresh that works again clears its own earlier error, nothing else.
        if not recovered:
            recovered = str(self.ui.query_one("#status", Static).content).startswith(
                "Refresh failed"
            )
        focused = self.ui.focused()
        focused_id = focused.id if focused is not None else None
        if self.conversation_state.selected_id is not None and focused_id == "composer":
            enter_hint = (
                "Enter sends reply"
                if self.composer_state.reply_target is not None
                else "Enter sends"
            )
            status_text = f"{len(self.conversation_state.conversations)} conversations. {enter_hint}; Esc goes back."
        elif self.conversation_state.selected_id is not None and isinstance(
            focused, ConversationView
        ):
            enter_hint = (
                "Enter focuses the composer"
                if self.selection_state.message_cursor_id is not None
                else "Up selects a message"
            )
            status_text = (
                f"{len(self.conversation_state.conversations)} conversations. {enter_hint}."
            )
        else:
            status_text = (
                f"{len(self.conversation_state.conversations)} conversations. "
                "Enter opens a chat; / searches."
            )
        self.status._set_status(
            status_text,
            tone="ok",
            priority=1 if manual else 0,
            force=recovered,
        )
        return True

    async def _refresh_all(self, *, manual: bool = False) -> None:
        refreshed = await self._refresh_conversations(manual=manual)
        if not refreshed or self.lifecycle.shutting_down or self.lifecycle.modal_depth:
            return
        thread_id = self.conversation_state.selected_id
        if thread_id is not None:
            await self.conversation._load_messages(
                thread_id, preserve_scroll=not manual, refresh=manual
            )
        self._show_pending_notices()

    def _show_pending_notices(self) -> None:
        """Show what the helper reported after an earlier request was answered.

        A message that was sent is delivered even when its follow-up failed, so
        the helper reports that failure as a notice instead of an error.
        """
        if self.lifecycle.shutting_down:
            return
        take_notices = getattr(self.session.backend, "take_notices", None)
        if take_notices is None:
            return
        for notice in take_notices():
            self.status._set_status(notice, tone="error", priority=2, force=True)

    def _refresh_tick(self) -> None:
        now = time.monotonic()
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.auto_refresh_running
            or self.lifecycle.first_refresh_running
            or self.lifecycle.modal_depth
            or self.composer_state.sending
            or self.composer_state.transferring
            or (now - self.history_state.user_scroll_intent_at < 0.8)
        ):
            return
        # Adaptive idle backoff when untouched in background: 3s active, 6s after
        # 60s idle, 12s after 5m idle. Resets immediately on any input or change.
        idle = now - self.lifecycle.last_activity_at
        if idle > 300.0:
            self.lifecycle.idle_poll_skip = (self.lifecycle.idle_poll_skip + 1) % 4
            if self.lifecycle.idle_poll_skip != 0:
                return
        elif idle > 60.0:
            self.lifecycle.idle_poll_skip = (self.lifecycle.idle_poll_skip + 1) % 2
            if self.lifecycle.idle_poll_skip != 0:
                return
        self.lifecycle.auto_refresh_running = True
        self.ui.run_worker(
            self._run_auto_refresh(),
            name="m-tui-auto-refresh",
            exclusive=False,
            exit_on_error=False,
        )

    async def _run_auto_refresh(self) -> None:
        try:
            await self._refresh_all()
        finally:
            self.lifecycle.auto_refresh_running = False

    def _schedule_meta_ai_follow_up(self, thread_id: str) -> None:
        """Poll promptly after sending a @Meta AI prompt so replies appear live."""
        if self.lifecycle.shutting_down or self.ui.is_headless():
            return
        self.lifecycle.last_activity_at = time.monotonic()
        self.lifecycle.idle_poll_skip = 0
        for delay in (2.8, 5.6, 9.5):
            self.ui.set_timer(
                delay,
                lambda tid=thread_id: self._meta_ai_follow_up_tick(tid),
            )

    def _meta_ai_follow_up_tick(self, thread_id: str) -> None:
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.auto_refresh_running
            or self.lifecycle.modal_depth
            or self.composer_state.sending
            or self.composer_state.transferring
            or self.conversation_state.selected_id != thread_id
        ):
            return
        self.lifecycle.last_activity_at = time.monotonic()
        self.lifecycle.idle_poll_skip = 0
        self.lifecycle.auto_refresh_running = True
        self.ui.run_worker(
            self._run_auto_refresh(),
            name="m-tui-meta-ai-refresh",
            exclusive=False,
            exit_on_error=False,
        )

    async def action_refresh(self) -> None:
        if self.lifecycle.first_refresh_running:
            self.status._set_status(
                "Still connecting; the first refresh is already running.",
                tone="busy",
                priority=1,
                force=True,
            )
            return
        await self._refresh_all(manual=True)
