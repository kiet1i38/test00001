from __future__ import annotations

from dataclasses import dataclass

from rich.text import Text
from textual.geometry import Region

from m_tui import view_once as view_once_flow
from m_tui.media_group import _is_generated_caption
from m_tui.message_times import MessageTiming, local_time_text, sender_line
from m_tui.models import Message
from m_tui.ui.widgets.conversation import ConversationView


@dataclass(kw_only=True, eq=False, repr=False)
class LayoutRenderer:
    def _view_region(self, widget) -> Region:
        """Widget region in the conversation view's scroll content coordinates.

        ``virtual_region`` is relative to the immediate parent; tiles live
        inside a MediaGroup, so accumulate offsets up to the scroll view.
        """
        region = widget.virtual_region
        node = widget.parent
        while node is not None and not isinstance(node, ConversationView):
            region = region.translate(node.virtual_region.offset)
            node = node.parent
        return region

    def _group_header_text(self, message: Message, timing: MessageTiming | None = None) -> Text:
        """One sender line for a group, with any real caption text once.

        A new day opens above the sender line, inside the same header row, so
        a group needs no extra widget to carry its separator.
        """
        if timing is None:
            timing = MessageTiming(time_text=local_time_text(message.timestamp_ms))
        line = Text()
        if timing.date_separator:
            line.append(timing.date_separator, style="dim #86aeb2")
            line.append("\n")
        line.append_text(
            sender_line(
                message,
                show_sender=timing.show_sender,
                time_text=timing.time_text,
            )
        )
        text = view_once_flow.display_text(message)
        kind = message.attachment_kind or "file"
        if message.attachment_id and _is_generated_caption(text, kind):
            text = ""
        if text:
            line.append("  ")
            line.append(text)
        return line
