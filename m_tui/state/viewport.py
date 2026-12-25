from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True)
class ViewportState:
    pending_media_boxes: dict[tuple[str, str, str, int], tuple[int, int]] = field(
        default_factory=dict
    )
    media_wanted: set[str] = field(default_factory=set)
    media_wanted_widgets: set[tuple[str, str, int]] = field(default_factory=set)
    media_active: set[str] = field(default_factory=set)
    media_active_widgets: set[tuple[str, str, int]] = field(default_factory=set)
    media_manual_wanted: set[str] = field(default_factory=set)
    media_manual_widgets: set[tuple[str, str, int]] = field(default_factory=set)
    media_wanted_clock: int = 0
    media_cell_sizes: dict[tuple[str, str, str, int], tuple[int, int]] = field(default_factory=dict)
    media_cell_width: int | None = None
    media_displayed: set[tuple[str, str, str, int]] = field(default_factory=set)
