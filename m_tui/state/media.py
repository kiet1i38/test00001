from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image as PILImage


@dataclass(slots=True)
class MediaState:
    media_decode_box: dict[str, tuple[int, int]] = field(default_factory=dict)
    media_size_cache_loaded: bool = False
    media_size_flush_running: bool = False
    media_learned_sizes: set[str] = field(default_factory=set)
    media_ready: dict[str, Path] = field(default_factory=dict)
    media_images: dict[str, PILImage.Image] = field(default_factory=dict)
    media_poster: dict[str, Path] = field(default_factory=dict)
    media_poster_images: dict[str, PILImage.Image] = field(default_factory=dict)
    media_poster_failed: set[str] = field(default_factory=set)
    media_duration: dict[str, float] = field(default_factory=dict)
    media_detected: dict[str, str] = field(default_factory=dict)
    media_revalidating: set[str] = field(default_factory=set)
    media_image_loading: set[str] = field(default_factory=set)
    media_last_wanted: dict[str, int] = field(default_factory=dict)
    media_decoded_bytes: dict[str, int] = field(default_factory=dict)
    media_decode_threads: dict[str, str] = field(default_factory=dict)
    media_load_tokens: dict[str, int] = field(default_factory=dict)
    media_load_token_counter: int = 0
