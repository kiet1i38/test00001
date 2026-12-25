from __future__ import annotations

from m_tui.models import Message

_TEXT_PRESENTATION_DEFAULTS = frozenset("❤☺☹✌☝✏☠♥✔☀⚡✈☎⏰⌚⌛⎈➰➿⬛⬜")


def _display_emoji(emoji: str) -> str:
    """Normalize an emoji for display by appending U+FE0F where needed.

    Only affects single base characters that default to text presentation.
    Sequences already containing FE0F, ZWJ, skin tones, flags, or keycaps
    are left unchanged. The model value is never modified.
    """
    if len(emoji) != 1:
        return emoji
    if emoji in _TEXT_PRESENTATION_DEFAULTS:
        return emoji + "\ufe0f"
    return emoji


def _kind_label(kind: str, detected: str = "") -> str:
    """Human-readable label for an attachment kind."""
    if detected == "gif" or kind == "gif":
        return "GIF"
    if kind == "video" or detected == "video":
        return "Video"
    if kind == "image" or detected == "image":
        return "Photo"
    return "Attachment"


_SENT_VIEW_ONCE_NOUNS = {
    "[View-once photo sent]": "view-once photo",
    "[View-once photo sent: opened]": "view-once photo",
    "[View-once video sent]": "view-once video",
    "[View-once video sent: opened]": "view-once video",
    "[Replay photo sent]": "replay photo",
    "[Replay photo sent: opened]": "replay photo",
    "[Replay video sent]": "replay video",
    "[Replay video sent: opened]": "replay video",
}


def _sent_view_once_text(message: Message) -> str:
    """Why an own sent view-once row cannot be opened or saved here."""
    if not message.from_me:
        return ""
    noun = _SENT_VIEW_ONCE_NOUNS.get(str(message.text), "")
    if not noun:
        return ""
    return (
        f"You sent this {noun}, so it is recipient-only: there is nothing here "
        "to open or save. Use your original file instead."
    )
