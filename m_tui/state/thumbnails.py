from __future__ import annotations

from dataclasses import dataclass, field

from PIL import Image as PILImage

from m_tui.models import Message


@dataclass(slots=True)
class ThumbnailsState:
    reply_targets: dict[str, list[Message]] = field(default_factory=dict)
    reply_thumb_targets: dict[str, Message] = field(default_factory=dict)
    reply_thumb_boxes: dict[tuple[str, int], tuple[int, int]] = field(default_factory=dict)
    reply_thumbs: dict[str, tuple[tuple[int, int], PILImage.Image]] = field(default_factory=dict)
    reply_thumb_active: set[str] = field(default_factory=set)
    reply_thumb_failed: set[str] = field(default_factory=set)
    reply_thumb_loading: dict[str, int] = field(default_factory=dict)
    reply_thumb_width: int | None = None
