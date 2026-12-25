from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class PlaybackState:
    media_viewer_key: str | None = None
    media_viewer_opening: bool = False
    media_viewer_widget: tuple[str, str, int] | None = None
    media_viewer_message_id: str | None = None
    kitty_graphics: bool = False
    sixel_graphics: bool = False
    sixel_fast_scroll: bool = False
    inline_resume_after_modal: bool = False
    inline_resize_generation: int = 0
    inline_missing_mpv_notified: bool = False
