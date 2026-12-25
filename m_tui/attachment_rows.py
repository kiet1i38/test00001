"""One-row attachment summaries for the chat log.

Pure text builders shared by the audio player row, the document file row
and the chat-list preview.  Names come from untrusted message text, so
every helper sanitizes control and bidi-override characters and never
produces markup.
"""

from __future__ import annotations

import re

from .media import format_duration

# C0/C1 controls, bidi embeddings/overrides/isolates, LRM/RLM, BOM and
# zero-width characters must never reach the terminal from a file name.
_UNSAFE_NAME_RE = re.compile(
    "[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]"
)

# Backend-generated captions (see native media text builders).
_CAPTION_PREFIXES = (
    "Shared a file:",
    "Shared an image:",
    "Shared an attachment",
    "Shared a video:",
    "Shared a photo:",
    "Shared a GIF:",
)

# Generic voice-message names like "audio.opus" carry no real information.
_GENERIC_AUDIO_RE = re.compile(r"^audio\.[a-z0-9]{1,8}$", re.IGNORECASE)

# Progress bar at most this many columns wide.
AUDIO_BAR_MAX = 30


def sanitize_display_name(name: str) -> str:
    """Strip control and bidi-override characters from an untrusted name."""
    return _UNSAFE_NAME_RE.sub("", name)


def middle_truncate(name: str, budget: int) -> str:
    """Shorten a long name in the middle, keeping the extension."""
    if budget <= 0:
        return ""
    if len(name) <= budget:
        return name
    dot = name.rfind(".")
    ext = name[dot:] if 0 < dot < len(name) - 1 else ""
    if ext and len(ext) <= budget - 3:
        stem_budget = budget - len(ext) - 1
        if stem_budget >= 2:
            return name[:stem_budget] + "\u2026" + ext
    return name[: max(1, budget - 1)] + "\u2026"


def caption_attachment_name(text: str) -> str | None:
    """Extract the sanitized file name from a backend-generated caption."""
    for prefix in _CAPTION_PREFIXES:
        if text.startswith(prefix):
            name = text[len(prefix):].lstrip(": ").strip()
            name = sanitize_display_name(name)
            return name or None
    return None


def safe_file_suggestion(name: str | None) -> str | None:
    """A save-dialog name suggestion: no separators, no leading dots."""
    if not name:
        return None
    cleaned = name.replace("/", "_").replace("\\", "_").lstrip(".").strip()
    if not cleaned:
        return None
    return middle_truncate(cleaned, 80)


def audio_label(name: str | None) -> str:
    """Real file name when it is not generic, else 'Voice message'."""
    if not name:
        return "Voice message"
    if _GENERIC_AUDIO_RE.match(name):
        return "Voice message"
    return name


def format_size(size_bytes: int) -> str:
    """Human size like '1.2 MB'; only called when the size is known."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def file_type_label(name: str | None) -> str:
    """Upper-case extension as the file type, or '' when there is none."""
    if not name:
        return ""
    dot = name.rfind(".")
    if dot <= 0 or dot >= len(name) - 1:
        return ""
    return name[dot + 1:].upper()


def _fit(row: str, width: int) -> str:
    if width > 0 and len(row) > width:
        return row[:width]
    return row


def audio_row_text(
    label: str,
    *,
    duration: float,
    position: float,
    state: str,
    width: int,
) -> str:
    """One compact row for an audio attachment.

    ``state`` is 'idle', 'playing' or 'paused'.  Idle shows the duration
    and the key hint; playing/paused show a progress bar (at most
    AUDIO_BAR_MAX columns, shrinking on narrow windows) and the position.
    The row never exceeds ``width`` so it always stays one line tall.
    """
    icon = "\u23f8" if state == "playing" else "\u25b6"
    label = middle_truncate(label, max(8, width // 3)) if width > 0 else label
    if state == "idle":
        row = f"{icon} {label}"
        if duration > 0:
            row += f"  {format_duration(duration)}"
        row += "   o plays, F5 saves"
        return _fit(row, width)
    position = max(0.0, position)
    time_text = f"{format_duration(position)} / {format_duration(duration)}"
    prefix = f"{icon} {label}  "
    suffix = f"  {time_text}"
    bar_budget = width - len(prefix) - len(suffix) if width > 0 else AUDIO_BAR_MAX
    bar_width = max(0, min(AUDIO_BAR_MAX, bar_budget))
    if bar_width >= 3:
        fraction = min(1.0, position / duration) if duration > 0 else 0.0
        filled = int(round(fraction * (bar_width - 1)))
        filled = min(max(0, filled), bar_width - 1)
        bar = "\u2501" * filled + "\u2578" + "\u2500" * (bar_width - filled - 1)
        return _fit(prefix + bar + suffix, width)
    return _fit(f"{icon} {label}  {time_text}", width)


def file_row_text(
    name: str | None,
    *,
    size_bytes: int = 0,
    width: int = 0,
) -> str:
    """One row for a document: '▤ report.pdf   PDF, 1.2 MB   F5 saves'.

    The name is shortened in the middle (keeping the extension) to whatever
    space remains after the type/size details and the F5 hint, so the row
    never wraps and the hint survives on narrow windows when possible.
    """
    details: list[str] = []
    type_label = file_type_label(name)
    if type_label:
        details.append(type_label)
    if size_bytes > 0:
        details.append(format_size(size_bytes))
    suffix = ""
    if details:
        suffix += "   " + ", ".join(details)
    suffix += "   F5 saves"
    display = name or "File"
    if width > 0:
        budget = width - len("\u25a4 ") - len(suffix)
        display = middle_truncate(display, max(4, budget))
    row = f"\u25a4 {display}{suffix}"
    return _fit(row, width)


def preview_text(preview: str) -> str:
    """Chat-list preview: generated captions become short UI labels.

    UI-only transformation; the native message text is unchanged.
    """
    if "\n" in preview:
        # Multi-line text is a real caption, never a generated one-liner.
        return preview
    if preview.startswith(("Shared an image:", "Shared a photo:")):
        return "Photo"
    if preview.startswith("Shared a video:"):
        return "Video"
    if preview.startswith("Shared a GIF:"):
        return "GIF"
    if preview.startswith("Shared an attachment"):
        return "File"
    if preview.startswith("Shared a file:"):
        name = caption_attachment_name(preview)
        if not name:
            return "File"
        if _GENERIC_AUDIO_RE.match(name):
            return "Voice message"
        return f"File: {middle_truncate(name, 24)}"
    return preview
