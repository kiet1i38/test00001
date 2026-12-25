from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass(slots=True)
class LifecycleState:
    modal_generation: int = 0
    started: bool = False
    shutting_down: bool = False
    close_started: bool = False
    modal_depth: int = 0
    refreshing: bool = False
    auto_refresh_running: bool = False
    focus_composer_when_idle: bool = False
    app_focused: bool = True
    ui_ready: bool = False
    width: int = 80
    status_priority: int = 0
    first_refresh_running: bool = False
    last_malloc_trim: float = 0.0
    malloc_trim_pending: bool = False
    last_activity_at: float = field(default_factory=time.monotonic)
    idle_poll_skip: int = 0
    last_refresh_failed: bool = False
