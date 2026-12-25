from __future__ import annotations

from dataclasses import dataclass, field

from m_tui.message_window import WindowSlice


@dataclass(slots=True)
class HistoryState:
    history_paint_pending: set[str] = field(default_factory=set)
    history_paint_scheduled: set[str] = field(default_factory=set)
    history_paint_withheld: dict[str, int] = field(default_factory=dict)
    history_paint_started: dict[str, float] = field(default_factory=dict)
    history_paint_releasing: bool = False
    history_paint_suppress: bool = False
    message_window: WindowSlice[tuple[str, str, int]] = field(
        default_factory=lambda: WindowSlice(0, 0, ())
    )
    window_extension_pending: bool = False
    window_extension_token: int = 0
    window_trim_token: int = 0
    history_loading: set[str] = field(default_factory=set)
    history_exhausted: set[str] = field(default_factory=set)
    history_error: dict[str, str] = field(default_factory=dict)
    history_generation: int = 0
    history_hold: dict[str, tuple[tuple[str, str, int], int]] = field(default_factory=dict)
    history_scroll_adjustment: bool = False
    last_user_input_time: float = 0.0
    user_scroll_intent_at: float = 0.0
    history_gesture_failed: bool = False
    history_pin_deferred: bool = False
    history_request_at_top: bool = True
