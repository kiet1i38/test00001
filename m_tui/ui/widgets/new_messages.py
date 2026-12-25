from __future__ import annotations

from rich.text import Text
from textual import events
from textual.widgets import Static


def new_messages_label(count: int) -> str:
    """The badge and hint text for ``count`` pending arrivals."""
    return f"↓ {count} new" if count < 100 else "↓ 99+ new"


class NewMessagesButton(Static):
    """The clickable "↓ N new" strip between the log and the reply bar."""

    can_focus = False

    def __init__(self) -> None:
        super().__init__(Text(""), id="new-messages", markup=False)
        self._count = 0

    @property
    def count(self) -> int:
        return self._count

    def set_count(self, count: int) -> None:
        if count == self._count:
            return
        self._count = count
        if count <= 0:
            self.update(Text(""))
            self.display = False
            return
        self.update(Text(new_messages_label(count)))
        self.display = True

    def on_click(self, event: events.Click) -> None:
        event.stop()
        handler = getattr(self.app, "_jump_to_latest", None)
        if handler is not None:
            handler()
