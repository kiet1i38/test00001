from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from rich.text import Text
from textual.geometry import Offset
from textual.widgets import Input, ListView, Static

from m_tui.attachment_rows import preview_text
from m_tui.models import Conversation
from m_tui.runtime import RuntimeResources
from m_tui.state.composer import ComposerState
from m_tui.state.conversation import ConversationState
from m_tui.state.lifecycle import LifecycleState
from m_tui.ui.ports import TextualPorts
from m_tui.ui.widgets.inbox import ConversationItem, InboxListView
from m_tui.ui.widgets.inputs import SearchInput

if TYPE_CHECKING:
    from m_tui.controllers.composer import ComposerController
    from m_tui.controllers.conversation import ConversationController
    from m_tui.controllers.selection import SelectionController
    from m_tui.ui.status import StatusController


@dataclass(kw_only=True, eq=False, repr=False)
class InboxController:
    composer: ComposerController = field(init=False)
    composer_state: ComposerState
    conversation: ConversationController = field(init=False)
    conversation_state: ConversationState
    lifecycle: LifecycleState
    resources: RuntimeResources
    selection: SelectionController
    status: StatusController
    ui: TextualPorts

    def _filtered_conversations(self) -> list[Conversation]:
        query = self.ui.query_one("#search", Input).value.strip().casefold()
        if not query:
            return list(self.conversation_state.conversations)
        return [
            c
            for c in self.conversation_state.conversations
            if query in " ".join((str(c.id), str(c.title), str(c.preview))).casefold()
        ]

    @staticmethod
    def _update_static_text(
        widget: Static, text: Text, *, layout: bool = True, force: bool = False
    ) -> None:
        """Update a Static only when its plain text or styling actually changed."""
        old = widget.content
        if not force and isinstance(old, Text):
            if old.plain == text.plain and old.spans == text.spans and old.style == text.style:
                return
        elif not force and str(old) == text.plain and not text.spans and not text.style:
            return
        widget.update(text, layout=layout)

    def _inbox_anchor(self, inbox: ListView) -> tuple[str | None, int]:
        """Return the top visible conversation and its row within the viewport."""
        scroll_y = inbox.scroll_offset.y
        if scroll_y <= 0:
            return None, 0
        for item in inbox.children:
            if not isinstance(item, ConversationItem):
                continue
            region = item.virtual_region
            if region.bottom > scroll_y:
                return item.conversation_id, region.y - scroll_y
        return None, 0

    async def _rebuild_inbox(self, *, reset_highlight: bool = False) -> None:
        if not self.lifecycle.ui_ready or self.lifecycle.shutting_down:
            return
        inbox = self.ui.query_one("#inbox", InboxListView)
        async with self.resources._inbox_lock:
            if not self.lifecycle.ui_ready or self.lifecycle.shutting_down:
                return
            filtered = self._filtered_conversations()
            desired_ids = [str(conversation.id) for conversation in filtered]
            old_items = list(inbox.children)
            if all(isinstance(item, ConversationItem) for item in old_items):
                old_rows = list(old_items)
            else:
                old_rows = []
            old_ids = [item.conversation_id for item in old_rows]
            # While searching, the highlight is the search's own cursor, so a
            # refresh that reorders the inbox keeps it on the same chat.
            searching = self._search_focused()
            previous_id = (
                self.conversation_state.highlighted_id
                if searching
                else self.conversation_state.selected_id
            ) or self.conversation_state.highlighted_id
            if reset_highlight:
                previous_id = None
            expected_index = next(
                (
                    p
                    for p, conversation_id in enumerate(desired_ids)
                    if conversation_id == previous_id
                ),
                None,
            )
            if expected_index is None and filtered:
                expected_index = 0
            expected_highlight = desired_ids[expected_index] if expected_index is not None else None
            highlight_ok = (
                inbox.index == expected_index
                and self.conversation_state.highlighted_id == expected_highlight
                and [item.conversation_id for item in old_rows if item.highlighted]
                == ([expected_highlight] if expected_highlight is not None else [])
            )
            if (
                len(old_rows) == len(old_items) == len(filtered)
                and old_ids == desired_ids
                and highlight_ok
                and all(
                    item.title_text == str(conversation.title)
                    and item.preview_text == preview_text(str(conversation.preview))
                    for item, conversation in zip(old_rows, filtered)
                )
            ):
                self.conversation_state.visible_conversations = filtered
                self._update_static_text(
                    self.ui.query_one("#inbox-count", Static),
                    Text(f"{len(filtered)}/{len(self.conversation_state.conversations)}"),
                    layout=False,
                )
                return

            had_focus = inbox.has_focus
            scroll_offset = inbox.scroll_offset
            anchor_id, anchor_offset = self._inbox_anchor(inbox)
            order_changed = old_ids != desired_ids or len(old_rows) != len(old_items)
            old_by_id = {item.conversation_id: item for item in old_rows}
            reusable = (
                bool(old_rows)
                and len(old_by_id) == len(old_rows)
                and len(set(desired_ids)) == len(desired_ids)
                and any(conversation_id in old_by_id for conversation_id in desired_ids)
            )

            inbox._highlight_suspensions += 1
            try:
                if not reusable:
                    if old_items:
                        await inbox.remove_children(old_items)
                    current = [ConversationItem(conversation) for conversation in filtered]
                    if current:
                        await inbox.extend(current)
                else:
                    current = list(old_rows)
                    for position, conversation in enumerate(filtered):
                        conversation_id = str(conversation.id)
                        if (
                            position < len(current)
                            and current[position].conversation_id == conversation_id
                        ):
                            item = current[position]
                        else:
                            item = old_by_id.get(conversation_id)
                            if item is not None:
                                old_position = current.index(item)
                                inbox.move_child(item, before=current[position])
                                current.pop(old_position)
                                current.insert(position, item)
                            else:
                                item = ConversationItem(conversation)
                                if position < len(current):
                                    await inbox.mount(item, before=current[position])
                                else:
                                    await inbox.mount(item)
                                current.insert(position, item)
                        item.update_conversation(conversation)
                    removals = current[len(filtered) :]
                    if removals:
                        await inbox.remove_children(removals)
                    current = current[: len(filtered)]

                self.conversation_state.visible_conversations = filtered
                index = expected_index
                inbox.index = index
                self.conversation_state.highlighted_id = (
                    str(filtered[index].id) if index is not None else None
                )
                for position, item in enumerate(current):
                    highlighted = position == index
                    if item.highlighted != highlighted:
                        item.highlighted = highlighted
            finally:
                inbox._highlight_suspensions -= 1

            self._update_static_text(
                self.ui.query_one("#inbox-count", Static),
                Text(f"{len(filtered)}/{len(self.conversation_state.conversations)}"),
                layout=False,
            )
            if had_focus and self.ui.focused() is None:
                inbox.focus()
            if order_changed and (anchor_id is not None or scroll_offset.y > 0):
                self.ui.call_after_refresh(
                    self._restore_inbox_scroll,
                    inbox,
                    scroll_offset,
                    anchor_id,
                    anchor_offset,
                )

    def _restore_inbox_scroll(
        self,
        inbox: ListView,
        offset: Offset,
        anchor_id: str | None = None,
        anchor_offset: int = 0,
    ) -> None:
        if self.lifecycle.shutting_down or not self.lifecycle.ui_ready:
            return
        y = offset.y
        if anchor_id is not None:
            anchor = next(
                (
                    item
                    for item in inbox.children
                    if isinstance(item, ConversationItem) and item.conversation_id == anchor_id
                ),
                None,
            )
            if anchor is not None:
                y = anchor.virtual_region.y - anchor_offset
        y = min(max(0, y), max(0, inbox.max_scroll_y))
        if y != inbox.scroll_offset.y or offset.x != inbox.scroll_offset.x:
            inbox.scroll_to(x=offset.x, y=y, animate=False, immediate=True, release_anchor=False)

    def action_search(self) -> None:
        if self.lifecycle.shutting_down or self.lifecycle.modal_depth:
            return
        if self.conversation_state.selected_id is not None:
            self.selection._clear_message_selection()
            self.composer._save_draft()
            if self.lifecycle.width < self.ui.NARROW_WIDTH():
                # The chat stays open underneath, but the inbox and its
                # search field must be on screen so typing is visible.
                self.ui.screen().set_class(True, "searching")
        self.status._set_status(
            "Search conversations; Enter opens the highlighted match.",
            priority=1,
            force=True,
        )
        self.ui.query_one("#search", SearchInput).focus()

    def _search_focused(self) -> bool:
        focused = self.ui.focused()
        return focused is not None and focused.id == "search"

    def _leave_search_view(self) -> None:
        """Close the narrow search overlay and return to the open chat."""
        self.ui.screen().set_class(False, "searching")
        thread_id = self.conversation_state.selected_id
        composer = self.ui.query_one("#composer", Input)
        if (
            thread_id is not None
            and not composer.disabled
            and not self.lifecycle.modal_depth
            and not self.composer_state.sending
            and not self.composer_state.transferring
        ):
            composer.focus()
            self.status._set_status(
                f"{self.conversation._title_for(thread_id)}. Enter sends; Esc goes back.",
                priority=1,
                force=True,
            )

    def _handle_search_move(self, key: str) -> bool:
        """Up/Down in the search field move the highlighted conversation."""
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or not self.lifecycle.ui_ready
        ):
            return False
        inbox = self.ui.query_one("#inbox", InboxListView)
        count = len(self.conversation_state.visible_conversations)
        if count == 0:
            return False
        current = inbox.index if inbox.index is not None else 0
        index = current + (1 if key == "down" else -1)
        index = max(0, min(index, count - 1))
        if index == current:
            return True
        inbox.index = index
        self.conversation_state.highlighted_id = str(
            self.conversation_state.visible_conversations[index].id
        )
        return True
