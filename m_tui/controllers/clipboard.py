from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from textual import events
from textual.widgets import Input

from m_tui.attachment_rows import format_size
from m_tui.clipboard import (
    parse_pasted_file_paths,
    read_clipboard,
    windows_clipboard_has_image,
)
from m_tui.media import run_off_ui
from m_tui.runtime import RuntimeResources
from m_tui.state.composer import ComposerState
from m_tui.state.conversation import ConversationState
from m_tui.state.lifecycle import LifecycleState
from m_tui.ui.ports import TextualPorts
from m_tui.ui.widgets.conversation import ConversationView
from m_tui.ui.widgets.inputs import ComposerInput

if TYPE_CHECKING:
    from m_tui.controllers.attachments import AttachmentsController
    from m_tui.controllers.composer import ComposerController
    from m_tui.ui.status import StatusController


def _join_pasted_lines(text: str) -> tuple[str, int]:
    """Fold pasted text into one composer line.

    Returns the joined text and how many non-blank lines it came from.
    The composer is a single-line field, so dropping lines would silently
    lose text: each line is trimmed, blank lines are skipped, and the rest
    are joined with one space.
    """
    lines = [line.strip() for line in text.splitlines()]
    kept = [line for line in lines if line]
    return " ".join(kept), len(kept)


@dataclass(kw_only=True, eq=False, repr=False)
class ClipboardController:
    attachments: AttachmentsController = field(init=False)
    composer: ComposerController = field(init=False)
    composer_state: ComposerState
    conversation_state: ConversationState
    lifecycle: LifecycleState
    resources: RuntimeResources
    status: StatusController = field(init=False)
    ui: TextualPorts

    def _poll_windows_ctrl_v(self) -> None:
        """Catch Ctrl+V on Windows Terminal when clipboard has an image/file.

        Windows Terminal binds Ctrl+V to User.paste, which only pastes
        CF_UNICODETEXT and silently swallows Ctrl+V when the clipboard holds
        only a screenshot (PrtSc / Win+Shift+S), copied image, or Explorer
        files.  Only triggers while this terminal tab has focus.
        """
        if self.lifecycle.shutting_down:
            return
        pressed = self.ui.is_windows_ctrl_v_pressed()
        was_pressed = self.composer_state.win_ctrl_v_down
        self.composer_state.win_ctrl_v_down = pressed
        if not pressed or was_pressed:
            return
        if (
            not self.lifecycle.app_focused
            or self.lifecycle.modal_depth
            or self.conversation_state.selected_id is None
            or self.composer_state.clipboard_reading
        ):
            return
        focused = self.ui.focused()
        if focused is not None and not isinstance(focused, (ComposerInput, ConversationView)):
            return
        if not self.ui.is_windows_terminal_foreground():
            return
        if not self.ui.windows_clipboard_has_non_text_media():
            return
        open_token = self.conversation_state.open_token
        marked_at = self.composer_state.last_paste_handled_at
        thread_id = self.conversation_state.selected_id
        self.ui.set_timer(
            0.045,
            lambda: self._complete_windows_ctrl_v_fallback(thread_id, marked_at, open_token),
        )

    def _complete_windows_ctrl_v_fallback(
        self, thread_id: str, marked_at: float, open_token: int
    ) -> None:
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.conversation_state.selected_id != thread_id
            or self.conversation_state.open_token != open_token
            or self.composer_state.last_paste_handled_at != marked_at
        ):
            return
        self._start_clipboard_paste(prefer_image=True)

    def _start_clipboard_paste(self, *, prefer_image: bool = False) -> None:
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.conversation_state.selected_id is None
        ):
            return
        self.composer_state.last_paste_handled_at = time.monotonic()
        if self.composer_state.sending or self.composer_state.transferring:
            self.status._set_status(
                "A send or transfer is already in progress; your draft is safe.",
                tone="busy",
                priority=1,
                force=True,
            )
            return
        if self.composer_state.clipboard_reading:
            return
        thread_id = self.conversation_state.selected_id
        self.composer_state.clipboard_generation += 1
        gen = self.composer_state.clipboard_generation
        self.composer_state.clipboard_reading = True
        self.ui.run_worker(
            self._read_and_apply_clipboard(thread_id, gen, prefer_image=prefer_image),
            name="m-tui-clipboard-read",
            exclusive=False,
            exit_on_error=False,
        )

    def _handle_ctrl_v(self, event: events.Key) -> bool:
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.conversation_state.selected_id is None
        ):
            return False
        event.stop()
        event.prevent_default()
        prefer_image = event.key in {"alt+v", "alt+shift+v", "alt+shift+V"}
        self._start_clipboard_paste(prefer_image=prefer_image)
        return True

    async def _read_and_apply_clipboard(
        self, thread_id: str, generation: int, *, prefer_image: bool = False
    ) -> None:
        try:
            result = await run_off_ui(
                read_clipboard,
                runner=self.resources._clipboard_runner,
                environ=self.resources._clipboard_environ,
                which=self.resources._clipboard_which,
                prefer_image=prefer_image,
            )
        finally:
            self.composer_state.clipboard_reading = False
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.conversation_state.selected_id != thread_id
            or generation != self.composer_state.clipboard_generation
            or self.composer_state.sending
            or self.composer_state.transferring
        ):
            return
        if result.kind == "files":
            self.attachments._stage_paths_for_thread(thread_id, list(result.paths))
        elif result.kind == "image":
            item, error = self.resources._staging.stage_clipboard_image(
                thread_id, result.image_bytes, result.mime_type
            )
            if error is not None:
                self.status._set_status(error, tone="error", priority=2, force=True)
            elif item is not None:
                composer = self.ui.query_one("#composer", Input)
                if not composer.disabled:
                    composer.focus()
                self.attachments._sync_staging_strip(preserve_pin=True)
                self.attachments._schedule_staged_thumbnail(thread_id, item)
                self.status._set_status(
                    f"Staged {item.display_name} ({format_size(item.size_bytes)}).",
                    tone="ok",
                    priority=2,
                    force=True,
                )
        elif result.kind == "text":
            self._insert_clipboard_text(result.text)
        elif result.kind == "unavailable":
            composer = self.ui.query_one("#composer", Input)
            if not composer.disabled and self.ui.clipboard():
                self._insert_clipboard_text(self.ui.clipboard())
        elif result.kind == "error":
            self.status._set_status(result.error, tone="error", priority=2, force=True)
        elif result.kind == "empty":
            self.status._set_status("Clipboard is empty.", priority=1, force=True)

    def _insert_clipboard_text(self, text: str) -> None:
        """Ctrl+V with text on the clipboard: insert it, joining lines."""
        if self._insert_pasted_text(text):
            return
        composer = self.ui.query_one("#composer", Input)
        if composer.disabled:
            return
        if self.ui.focused() is not composer:
            composer.focus()
        lines = text.splitlines()
        line = lines[0] if lines else ""
        if line:
            selection = composer.selection
            if selection.is_empty:
                composer.insert_text_at_cursor(line)
            else:
                composer.replace(line, *selection)
            self.composer._save_draft()

    def _insert_pasted_text(self, text: str) -> bool:
        """Fold a multi-line paste into the composer; False when single-line."""
        joined, line_count = _join_pasted_lines(text)
        if not joined or len(text.splitlines()) <= 1:
            return False
        composer = self.ui.query_one("#composer", Input)
        if composer.disabled:
            return False
        if self.ui.focused() is not composer:
            composer.focus()
        selection = composer.selection
        if selection.is_empty:
            composer.insert_text_at_cursor(joined)
        else:
            composer.replace(joined, *selection)
        self.composer._save_draft()
        if line_count > 1:
            self.status._set_status(
                f"Joined {line_count} lines into one message.",
                priority=1,
                force=True,
            )
        return True

    def _handle_paste_event(self, text: str) -> bool:
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.conversation_state.selected_id is None
        ):
            return False
        self.composer_state.last_paste_handled_at = time.monotonic()
        if os.name == "nt" and not text.strip():
            has_injected = (
                self.resources._clipboard_runner is not None
                or self.resources._clipboard_environ is not None
                or self.resources._clipboard_which is not None
            )
            if (not text and has_injected) or (not has_injected and windows_clipboard_has_image()):
                self._start_clipboard_paste(prefer_image=True)
                return True
        paths = parse_pasted_file_paths(text)
        if paths:
            if self.composer_state.sending or self.composer_state.transferring:
                self.status._set_status(
                    "A send or transfer is already in progress; your draft is safe.",
                    tone="busy",
                    priority=1,
                    force=True,
                )
                return True
            self.attachments._stage_paths_for_thread(self.conversation_state.selected_id, paths)
            return True
        # Not all paths: a multi-line paste becomes one joined message
        # instead of losing every line but the first.
        return self._insert_pasted_text(text)
