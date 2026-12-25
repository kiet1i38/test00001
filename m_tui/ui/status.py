from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from rich.text import Text
from textual.widgets import Static

from m_tui import view_once as view_once_flow
from m_tui.media_group import compute_media_groups
from m_tui.rendering.widget_keys import compute_widget_keys
from m_tui.runtime import RuntimeResources
from m_tui.state.composer import ComposerState
from m_tui.state.conversation import ConversationState
from m_tui.state.lifecycle import LifecycleState
from m_tui.state.selection import SelectionState
from m_tui.ui.ports import TextualPorts
from m_tui.ui.widgets.conversation import ConversationView
from m_tui.ui.widgets.new_messages import new_messages_label

if TYPE_CHECKING:
    from m_tui.controllers.composer import ComposerController
    from m_tui.controllers.conversation import ConversationController
    from m_tui.controllers.inbox import InboxController
    from m_tui.controllers.new_messages import NewMessagesController
    from m_tui.controllers.selection import SelectionController
    from m_tui.media_runtime.size_cache import SizeCacheController
    from m_tui.models import Message


@dataclass(kw_only=True, eq=False, repr=False)
class StatusController:
    composer: ComposerController = field(init=False)
    composer_state: ComposerState
    conversation: ConversationController = field(init=False)
    conversation_state: ConversationState
    inbox: InboxController = field(init=False)
    lifecycle: LifecycleState
    new_messages: NewMessagesController
    resources: RuntimeResources
    selection: SelectionController
    selection_state: SelectionState
    size_cache: SizeCacheController
    ui: TextualPorts

    def _update_shortcuts(self) -> None:
        if not self.lifecycle.ui_ready or not self.ui._screen_stack():
            return
        value = self._shortcut_label()
        self.inbox._update_static_text(self.ui.query_one("#shortcuts", Static), Text(value))

    def _shortcut_label(self) -> str:
        narrow = self.lifecycle.width < self.ui.NARROW_WIDTH()
        actions = "F2 emoji | F3 image | F4 file | F5 save"
        meta_ai_hint = self.composer._meta_ai_composer_hint()
        self.composer_state.meta_ai_hint_state = meta_ai_hint
        if meta_ai_hint:
            actions = f"{meta_ai_hint} | {actions}"
        focused = self.ui.focused()
        focused_id = focused.id if focused is not None else None
        pending = self.new_messages._pending_new_message_count()
        end_key = "End" if isinstance(focused, ConversationView) else "Ctrl+End"
        new_hint = f"{end_key} {new_messages_label(pending)} | " if pending else ""
        message = self.selection._message_for_cursor()
        if focused_id == "search":
            if self.conversation_state.selected_id is not None:
                value = f"Enter open match | Esc back | Ctrl+r refresh | Ctrl+q quit\n{actions}"
            else:
                value = f"Enter open match | Esc inbox | Ctrl+r refresh | Ctrl+q quit\n{actions} (open a chat first)"
        elif focused_id == "inbox":
            if self.conversation_state.selected_id is not None and not narrow:
                value = (
                    f"Enter open | / search | Ctrl+r refresh | Ctrl+q quit\n{actions} | Esc back"
                )
            else:
                value = f"Enter open | / search | Ctrl+r refresh | Ctrl+q quit\n{actions} (open a chat first)"
        elif (
            isinstance(focused, ConversationView)
            and self.selection_state.message_cursor_id is not None
            and message is not None
        ):
            return self._selection_label(message, new_hint)
        elif (
            isinstance(focused, ConversationView) or focused is None
        ) and self.conversation_state.selected_id is not None:
            if narrow:
                value = f"{actions}\n{new_hint}Up select message | Down composer | Esc inbox | Ctrl+r refresh | Ctrl+q quit"
            else:
                value = f"{actions} | {new_hint}Up select message | Down composer | Esc back\n/ search | Ctrl+r refresh | Ctrl+q quit"
        elif self.conversation_state.selected_id is not None and self.resources._staging.has_items(
            self.conversation_state.selected_id
        ):
            view_once_hint = ""
            conversation = self.conversation._conversation_for(self.conversation_state.selected_id)
            if (
                conversation is not None
                and conversation.encrypted
                and any(
                    item.view_once_eligible
                    for item in self.resources._staging.items(self.conversation_state.selected_id)
                )
            ):
                view_once_hint = " | F6 view once"
            paste_hint = "Ctrl+v/Alt+v paste" if os.name == "nt" else "Ctrl+v paste"
            meta_ai_lead = f"{meta_ai_hint} | " if meta_ai_hint else ""
            value = (
                f"{meta_ai_lead}Enter send{view_once_hint} | Backspace on empty "
                "box removes last | Esc clear\n"
                f"Up select message | {paste_hint} | Ctrl+r refresh | Ctrl+q quit"
            )
        elif self.composer_state.reply_target is not None:
            value = (
                f"{actions} | Enter send reply | Esc cancel reply\n"
                "Up select message | Ctrl+r refresh | Ctrl+q quit"
            )
        elif narrow and self.conversation_state.selected_id is not None:
            value = (
                f"{actions}\n{new_hint}Enter send | Up select message | Esc inbox | "
                "Ctrl+r refresh | Ctrl+q quit"
            )
        elif narrow:
            value = (
                f"Enter open | / search | Ctrl+r refresh | Ctrl+q quit\n"
                f"{actions} (open a chat first)"
            )
        elif focused_id == "composer" and self.conversation_state.selected_id is not None:
            paste_part = "Ctrl+v/Alt+v paste | " if os.name == "nt" else ""
            value = (
                f"{actions} | Enter send | Up select message | Esc back\n"
                f"{new_hint}{paste_part}Ctrl+r refresh | Ctrl+q quit"
            )
        elif self.conversation_state.selected_id is not None:
            value = (
                f"{actions} | Enter send | Up select message | Esc back\n"
                f"{new_hint}/ search | Ctrl+r refresh | Ctrl+q quit"
            )
        else:
            value = (
                f"Enter open | / search | Ctrl+r refresh | Ctrl+q quit\n"
                f"{actions} (open a chat first)"
            )
        return value

    def _selection_label(self, message: Message, new_hint: str) -> str:
        media_hint = ""
        if (
            not message.attachment_id
            and not message.unsent
            and view_once_flow.photo_open_mode(message) == view_once_flow.MODE_AVAILABLE
        ):
            media_hint = " | o open once"
        if message.attachment_id and not message.unsent:
            kind = message.attachment_kind or "file"
            player = self.resources._inline_player
            if player is not None and player.matches(
                str(self.conversation_state.selected_id or ""),
                str(message.id),
                self.size_cache._cache_key_for(message),
            ):
                action = "resume" if player.paused else "pause"
                media_hint = f" | o {action} | Esc stop | f full screen"
            elif kind == "image":
                media_hint = " | o open"
            elif kind == "video":
                media_hint = " | o play inline | f full screen"
            else:
                audio = self.resources._audio_player
                if (
                    audio is not None
                    and not audio.stopped
                    and audio.matches(
                        str(self.conversation_state.selected_id or ""),
                        str(message.id),
                        self.size_cache._cache_key_for(message),
                    )
                ):
                    action = "resume" if audio.paused else "pause"
                    media_hint = f" | o {action} | Esc stop"
                elif kind == "audio":
                    media_hint = " | o play"
        # Extra navigation hints go on the second line so the first
        # line keeps its old width and never wraps into an extra row
        # (a taller shortcuts bar would squeeze the conversation view).
        extra_hint = ""
        entries = compute_widget_keys(self.conversation_state.current_messages)
        units = compute_media_groups(entries)
        selected = self.selection._selected_entry(entries, units)
        if selected is not None and len(units[selected[0]]) > 1:
            extra_hint = "Left/Right photos | "
        audio = self.resources._audio_player
        if (
            audio is not None
            and not audio.stopped
            and audio.matches(
                str(self.conversation_state.selected_id or ""),
                str(message.id),
                self.size_cache._cache_key_for(message),
            )
        ):
            extra_hint = "Left/Right seek | "
        player = self.resources._inline_player
        if (
            player is not None
            and not player.stopped
            and player.seekable
            and player.matches(
                str(self.conversation_state.selected_id or ""),
                str(message.id),
                self.size_cache._cache_key_for(message),
            )
        ):
            extra_hint = "Left/Right seek | "
        # The media hint also lives on the second line: the first line
        # keeps a constant width so the shortcuts bar never wraps into
        # an extra row and squeezes the conversation view when playback
        # starts, pauses or stops.
        second_line = ""
        if media_hint:
            second_line = media_hint.removeprefix(" | ") + " | "
        if message.reply_to is not None and message.reply_to.id:
            second_line += "g original | "
        return (
            f"Up/Down select | {new_hint}c copy | r reply | e react"
            " | u unsend (own only) | Enter/Esc composer\n"
            f"{second_line}{extra_hint}Ctrl+r refresh | Ctrl+q quit"
        )

    def _set_status(
        self,
        message: str,
        *,
        tone: str = "info",
        priority: int = 0,
        force: bool = False,
    ) -> None:
        if not self.lifecycle.ui_ready:
            return
        if not force and priority < self.lifecycle.status_priority:
            return
        self.lifecycle.status_priority = priority
        status = self.ui.query_one("#status", Static)
        self.inbox._update_static_text(status, Text(message))
        for class_name, enabled in (
            ("busy", tone == "busy"),
            ("ok", tone == "ok"),
            ("error", tone == "error"),
        ):
            if status.has_class(class_name) != enabled:
                status.set_class(enabled, class_name)

    @staticmethod
    def _exception_text(exc: Exception) -> str:
        return str(exc) or exc.__class__.__name__
