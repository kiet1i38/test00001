from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from textual import events
from textual.geometry import Region, Size
from textual.widgets import Input

from m_tui.media_group import compute_media_groups
from m_tui.models import Message
from m_tui.rendering.widget_keys import compute_widget_keys
from m_tui.runtime import RuntimeResources
from m_tui.state.composer import ComposerState
from m_tui.state.conversation import ConversationState
from m_tui.state.history import HistoryState
from m_tui.state.lifecycle import LifecycleState
from m_tui.state.selection import SelectionState
from m_tui.ui.ports import TextualPorts
from m_tui.ui.widgets.conversation import ConversationView
from m_tui.ui.widgets.message import MessageWidget

if TYPE_CHECKING:
    from m_tui.controllers.composer import ComposerController
    from m_tui.controllers.history import HistoryController
    from m_tui.controllers.scroll import ScrollController
    from m_tui.rendering.layout import LayoutRenderer
    from m_tui.rendering.messages import MessagesRenderer
    from m_tui.ui.status import StatusController


@dataclass(kw_only=True, eq=False, repr=False)
class SelectionController:
    composer: ComposerController = field(init=False)
    composer_state: ComposerState
    conversation_state: ConversationState
    history: HistoryController
    history_state: HistoryState
    layout: LayoutRenderer
    lifecycle: LifecycleState
    messages: MessagesRenderer = field(init=False)
    resources: RuntimeResources
    scroll: ScrollController = field(init=False)
    selection_state: SelectionState
    status: StatusController = field(init=False)
    ui: TextualPorts

    def _clear_message_selection(self) -> None:
        self.selection_state.message_cursor_id = None
        self.selection_state.message_cursor_thread_id = None

    def _capture_selection_scroll_anchor(
        self,
    ) -> tuple[MessageWidget, Region, Size, Size, int] | None:
        """Capture row and layout geometry for a user-scroll visibility check."""
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or not self._selection_owns_scroll()
        ):
            return None
        view = self.ui._mounted_conversation()
        if view is None:
            return None
        entries = compute_widget_keys(self.conversation_state.current_messages)
        units = compute_media_groups(entries)
        selected = self._selected_entry(entries, units)
        if selected is None:
            return None
        widget = self.resources._message_widgets.get(entries[selected[1]][1])
        if widget is None or not widget.is_attached:
            return None
        viewport = (
            view.scrollable_content_region.height or view.content_region.height or view.size.height
        )
        return (
            widget,
            self.layout._view_region(widget),
            view.size,
            view.virtual_size,
            viewport,
        )

    def _clear_selection_after_user_scroll(self, anchor) -> None:
        """Clear a row made completely invisible by the gesture alone."""
        if self.lifecycle.shutting_down or self.lifecycle.modal_depth:
            return
        widget, region, size, virtual_size, viewport = anchor
        view = self.ui._mounted_conversation()
        if (
            view is None
            or not widget.is_attached
            or not self._selection_owns_scroll()
            or view.size != size
            or view.virtual_size != virtual_size
            or self.layout._view_region(widget) != region
            or viewport <= 0
            or region.height <= 0
        ):
            return
        scroll_y = view.scroll_offset.y
        if region.bottom > scroll_y and region.y < scroll_y + viewport:
            return
        previous_cursor_id = self.selection_state.message_cursor_id
        self._clear_message_selection()
        self.messages._refresh_selection_render(previous_cursor_id)
        self.status._set_status("Selection cleared; Up selects a message.", priority=1, force=True)

    def _selectable_message_ids(self) -> list[str]:
        return list(dict.fromkeys(m.id for m in self.conversation_state.current_messages if m.id))

    def _message_for_cursor(self) -> Message | None:
        if (
            self.conversation_state.selected_id is None
            or self.selection_state.message_cursor_id is None
            or self.selection_state.message_cursor_thread_id != self.conversation_state.selected_id
        ):
            return None
        album_index = self.selection_state.album_cursor.get(
            self.selection_state.message_cursor_id, 0
        )
        fallback: Message | None = None
        index = 0
        for message in self.conversation_state.current_messages:
            if message.id != self.selection_state.message_cursor_id:
                continue
            if fallback is None:
                fallback = message
            if index == album_index:
                return message
            index += 1
        return fallback

    def _selection_owns_scroll(self) -> bool:
        """True while message-selection mode owns the scroll position.

        While a message or tile is selected, automatic scroll-to-end (from
        culling passes or re-renders) must not move the view: it would undo
        the explicit selection scroll and cut the selected tile off.
        """
        return (
            self.conversation_state.selected_id is not None
            and self.selection_state.message_cursor_id is not None
            and self.selection_state.message_cursor_thread_id == self.conversation_state.selected_id
        )

    def _handle_composer_up(self, event: events.Key) -> bool:
        if (
            event.key != "up"
            or self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.composer_state.sending
            or self.composer_state.transferring
            or self.conversation_state.selected_id is None
            or self.conversation_state.rendered_thread_id != self.conversation_state.selected_id
            or self.conversation_state.loading_messages
        ):
            return False
        event.stop()
        event.prevent_default()
        self._select_latest_message()
        return True

    def _select_latest_message(self) -> None:
        """when scrolled up, select the lowest visible message;
        otherwise select the newest."""
        entries = compute_widget_keys(self.conversation_state.current_messages)
        units = compute_media_groups(entries)
        nav_units = self._nav_units(entries, units)
        if self.conversation_state.selected_id is None or not nav_units:
            self.status._set_status(
                "No messages with stable IDs are available to select.",
                tone="busy",
                priority=1,
                force=True,
            )
            return
        self.composer._save_draft()
        view = self.ui.query_one("#conversation", ConversationView)
        # Use content_region height; scrollable_content_region can be 0 in
        # headless/test environments before layout settles.
        view_height = view.content_region.height or view.size.height or 24
        scroll_y = view.scroll_offset.y
        # Check if the user has scrolled up from the bottom.  Exact test:
        # a 2-row tolerance would match one wheel notch.
        at_bottom = view.is_pinned or scroll_y >= view.max_scroll_y
        if at_bottom:
            target_entry = nav_units[-1][0]
        else:
            # Find the lowest visible unit.
            target_entry = nav_units[-1][0]  # fallback
            best_y = -1
            for unit in nav_units:
                for entry_index in unit:
                    widget = self.resources._message_widgets.get(entries[entry_index][1])
                    if widget is None:
                        continue
                    widget_y = self.layout._view_region(widget).y
                    if scroll_y <= widget_y < scroll_y + view_height:
                        if widget_y > best_y:
                            best_y = widget_y
                            target_entry = entry_index
                    break
        self.history._release_history_hold()
        previous_cursor_id = self.selection_state.message_cursor_id
        target = entries[target_entry]
        self.selection_state.message_cursor_thread_id = self.conversation_state.selected_id
        self.selection_state.message_cursor_id = str(target[0].id)
        self.selection_state.album_cursor[str(target[0].id)] = target[2]
        view.focus()
        self.messages._refresh_selection_render(previous_cursor_id)
        self.scroll._scroll_to_message(str(target[0].id))
        original_hint = (
            " g goes to the original;"
            if target[0].reply_to is not None and target[0].reply_to.id
            else ""
        )
        self.status._set_status(
            "Message selected. Up/Down move; r replies; e reacts; u unsends"
            f" own;{original_hint} Esc keeps the draft.",
            priority=1,
            force=True,
        )

    def _move_message_selection(self, delta: int) -> None:
        """Move to the previous/next message or group, skipping other tiles.

        Entering a group from above selects its first tile; from below its
        last tile.
        """
        entries = compute_widget_keys(self.conversation_state.current_messages)
        units = compute_media_groups(entries)
        nav_units = self._nav_units(entries, units)
        selected = self._selected_entry(entries, units)
        if selected is None:
            return
        unit_index, entry_index = selected
        # Find the nav index whose unit contains the selected entry.
        current_nav = None
        for nav_index, nav_unit in enumerate(nav_units):
            if entry_index in nav_unit:
                current_nav = nav_index
                break
        if current_nav is None:
            return
        new_nav = current_nav + delta
        if new_nav >= len(nav_units):
            self._exit_message_selection()
            return
        if new_nav < 0:
            # Up at the oldest message: check near-top, then record input.
            self.history._maybe_load_history_near_top()
            self.scroll._mark_user_scroll_intent(check_selection=False)
            return
        target_unit = nav_units[new_nav]
        # Moving down enters the target from above (first tile); moving up
        # enters it from below (last tile).
        target_entry = target_unit[0] if delta > 0 else target_unit[-1]
        target = entries[target_entry]
        # Selecting a different message releases the history hold.
        previous_cursor_id = self.selection_state.message_cursor_id
        self.history._release_history_hold()
        self.selection_state.message_cursor_id = str(target[0].id)
        self.selection_state.album_cursor[str(target[0].id)] = target[2]
        if (
            self.conversation_state.selected_id is not None
            and target[1] not in self.resources._message_widgets
        ):
            self.messages._render_messages(
                self.conversation_state.selected_id,
                self.conversation_state.current_messages,
                preserve_scroll=True,
                force=True,
                window_grow=self.ui.MESSAGE_WINDOW_GROW(),
                window_ensure=target[1],
            )
        else:
            self.messages._refresh_selection_render(previous_cursor_id)
        self.scroll._scroll_to_message(self.selection_state.message_cursor_id)

    def _move_album_selection(self, delta: int) -> None:
        """Move between tiles of the selected group, stopping at the ends."""
        if self.selection_state.message_cursor_id is None:
            return
        entries = compute_widget_keys(self.conversation_state.current_messages)
        units = compute_media_groups(entries)
        selected = self._selected_entry(entries, units)
        if selected is None:
            return
        unit_index, entry_index = selected
        unit = units[unit_index]
        if len(unit) < 2:
            return
        position = unit.index(entry_index)
        new_position = position + delta
        if new_position < 0 or new_position >= len(unit):
            return
        target = entries[unit[new_position]]
        previous_cursor_id = self.selection_state.message_cursor_id
        self.selection_state.message_cursor_id = str(target[0].id)
        self.selection_state.album_cursor[str(target[0].id)] = target[2]
        self.messages._refresh_selection_render(previous_cursor_id)
        self.scroll._scroll_to_message(self.selection_state.message_cursor_id)

    def _exit_message_selection(self) -> None:
        thread_id = self.conversation_state.selected_id
        previous_cursor_id = self.selection_state.message_cursor_id
        self._clear_message_selection()
        self.messages._refresh_selection_render(previous_cursor_id)
        if (
            thread_id is not None
            and not self.composer_state.sending
            and not self.composer_state.transferring
        ):
            self.ui.query_one("#composer", Input).focus()
        self.status._set_status("Composer focused; draft preserved.", priority=1, force=True)

    def _jump_to_reply_target(self, message: Message, album_index: int = 0) -> None:
        """Select the quoted attachment (or say why it cannot be shown)."""
        reply_to = message.reply_to
        if reply_to is None:
            return
        originals = [
            item
            for item in self.conversation_state.current_messages
            if reply_to.id and str(item.id) == str(reply_to.id)
        ]
        reason = ""
        if not reply_to.id:
            reason = "The original message is not known for this reply."
        elif not originals:
            reason = "The original message is further back. Scroll up to load older messages."
        elif any(item.unsent for item in originals):
            reason = "The original message was unsent."
        if reason:
            self.status._set_status(reason, tone="busy", priority=2, force=True)
            return
        entries = compute_widget_keys(self.conversation_state.current_messages)
        target = next(
            (
                entry
                for entry in entries
                if str(entry[0].id) == str(reply_to.id) and entry[2] == album_index
            ),
            None,
        )
        if target is None:
            # That part of the album is gone: show the first one instead.
            target = next(
                (entry for entry in entries if str(entry[0].id) == str(reply_to.id)),
                None,
            )
        if target is not None:
            album_index = target[2]
        target_key = target[1] if target is not None else None
        self.composer._save_draft()
        self.history._release_history_hold()
        # A jump is not a scroll gesture: it must never auto-load history.
        self.history_state.user_scroll_intent_at = 0.0
        previous_cursor_id = self.selection_state.message_cursor_id
        self.selection_state.message_cursor_thread_id = self.conversation_state.selected_id
        self.selection_state.message_cursor_id = str(reply_to.id)
        self.selection_state.album_cursor[str(reply_to.id)] = album_index
        self.ui.query_one("#conversation", ConversationView).focus()
        if self.conversation_state.selected_id is not None and (
            target_key is None or target_key not in self.resources._message_widgets
        ):
            self.messages._render_messages(
                self.conversation_state.selected_id,
                self.conversation_state.current_messages,
                preserve_scroll=True,
                force=True,
                window_grow=self.ui.MESSAGE_WINDOW_GROW(),
                window_ensure=target_key,
            )
        else:
            self.messages._refresh_selection_render(previous_cursor_id)
        self.scroll._scroll_to_message(str(reply_to.id))

    def _selected_entry(
        self,
        entries: list[tuple[Message, tuple[str, str, int], int, int]],
        units: list[list[int]],
    ) -> tuple[int, int] | None:
        """(unit index, entry index) of the selected tile, if any."""
        cursor = self.selection_state.message_cursor_id
        if (
            cursor is None
            or self.selection_state.message_cursor_thread_id != self.conversation_state.selected_id
        ):
            return None
        album_index = self.selection_state.album_cursor.get(cursor, 0)
        fallback: tuple[int, int] | None = None
        for unit_index, unit in enumerate(units):
            for entry_index in unit:
                message = entries[entry_index][0]
                if str(message.id) != cursor:
                    continue
                if fallback is None:
                    fallback = (unit_index, entry_index)
                if entries[entry_index][2] == album_index:
                    return unit_index, entry_index
        return fallback

    def _nav_units(
        self,
        entries: list[tuple[Message, tuple[str, str, int], int, int]],
        units: list[list[int]],
    ) -> list[list[int]]:
        """Units that can take the selection (they contain a message id)."""
        result = []
        for unit in units:
            selectable = [i for i in unit if str(entries[i][0].id)]
            if selectable:
                result.append(selectable)
        return result
