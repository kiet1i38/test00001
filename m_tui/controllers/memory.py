from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

from m_tui import gc_tune
from m_tui.media import run_off_ui
from m_tui.runtime import RuntimeResources
from m_tui.state.composer import ComposerState
from m_tui.state.conversation import ConversationState
from m_tui.state.history import HistoryState
from m_tui.state.lifecycle import LifecycleState
from m_tui.ui.ports import MemoryPorts


@dataclass(kw_only=True, eq=False, repr=False)
class MemoryController:
    composer_state: ComposerState
    conversation_state: ConversationState
    history_state: HistoryState
    lifecycle: LifecycleState
    resources: RuntimeResources
    ui: MemoryPorts

    def _gc_busy(self) -> bool:
        """True while a collection would interrupt active work."""
        player = self.resources._inline_player
        audio = self.resources._audio_player
        return (
            self.lifecycle.modal_depth > 0
            or self.composer_state.sending
            or self.composer_state.transferring
            or self.lifecycle.refreshing
            or self.conversation_state.loading_messages
            or self.lifecycle.auto_refresh_running
            or bool(self.history_state.history_loading)
            or (player is not None and not player.stopped and not player.paused)
            or (audio is not None and not audio.stopped and not audio.paused)
        )

    def _gc_mark_dirty(self) -> None:
        """Mark the heap dirty and arm the one-shot idle collect timer."""
        if self.lifecycle.shutting_down:
            return
        if gc_tune.mark_dirty():
            self._gc_arm()

    def _gc_note_widget_churn(self, n: int = 1) -> None:
        """Count mounted/removed message widgets; arm the timer at 50+."""
        if self.lifecycle.shutting_down:
            return
        if gc_tune.note_widget_churn(n):
            self._gc_arm()

    def _gc_arm(self) -> None:
        """Arm a one-shot timer for the idle collect; never ticks forever."""
        if self.resources._gc_dirty_timer is None and not self.lifecycle.shutting_down:
            self.resources._gc_dirty_timer = self.ui.set_timer(1.0, self._gc_on_dirty_timer)

    def _gc_on_dirty_timer(self) -> None:
        """One-shot idle collect; a busy or still-active app retries later."""
        self.resources._gc_dirty_timer = None
        if self.lifecycle.shutting_down:
            return
        if gc_tune.maybe_collect(busy=self._gc_busy()):
            return  # collected; the dirty flag is cleared
        if gc_tune.is_dirty():
            self._gc_arm()  # busy or not yet idle; retry later

    def _schedule_malloc_trim(self) -> None:
        """Return freed photo memory to the OS, off the UI thread.

        Rate-limited to one trim per MALLOC_TRIM_INTERVAL seconds; evictions
        that arrive inside the window set a pending flag and arm one trailing
        trim, so the last eviction of a burst is never lost.  Silently
        skipped on non-glibc platforms (see media.malloc_trim).
        """
        if self.lifecycle.shutting_down:
            return
        self.lifecycle.malloc_trim_pending = True
        self._pump_malloc_trim()

    def _pump_malloc_trim(self) -> None:
        if self.lifecycle.shutting_down or not self.lifecycle.malloc_trim_pending:
            return
        task = self.resources._malloc_trim_task
        if task is not None and not task.done():
            return  # a trim is in flight; its done callback re-pumps
        wait = self.ui.MALLOC_TRIM_INTERVAL() - (time.monotonic() - self.lifecycle.last_malloc_trim)
        if wait > 0:
            if self.resources._malloc_trim_timer is None:
                self.resources._malloc_trim_timer = self.ui.set_timer(
                    wait, self._on_malloc_trim_timer
                )
            return
        self.lifecycle.malloc_trim_pending = False
        self.lifecycle.last_malloc_trim = time.monotonic()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        # Keep a reference: a bare create_task result can be collected.
        task = loop.create_task(run_off_ui(self.ui.get_malloc_trim()))
        self.resources._malloc_trim_task = task
        task.add_done_callback(lambda _t: self._pump_malloc_trim())

    def _on_malloc_trim_timer(self) -> None:
        self.resources._malloc_trim_timer = None
        self._pump_malloc_trim()
