from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True)
class SelectionState:
    message_cursor_id: str | None = None
    message_cursor_thread_id: str | None = None
    rendered_cursor_id: str | None = None
    album_cursor: dict[str, int] = field(default_factory=dict)
