from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True)
class DownloadsState:
    media_loading: set[str] = field(default_factory=set)
    media_failed: set[str] = field(default_factory=set)
    media_errors: dict[str, str] = field(default_factory=dict)
    media_download_attempts: dict[str, int] = field(default_factory=dict)
    media_retry_pending: dict[str, tuple[str, str]] = field(default_factory=dict)
    media_manual_retry: set[str] = field(default_factory=set)
    media_queue: list[tuple[str, str, str]] = field(default_factory=list)
    media_queue_thread: str | None = None
    media_worker_running: bool = False
    media_worker_paused: bool = False
