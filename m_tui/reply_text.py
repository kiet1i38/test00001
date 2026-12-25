"""Tidy quote text for reply previews.

Pure text builders that turn a quoted message's raw text (plus its
attachment kinds) into one or two short rows for the reply quote.  No
Textual imports, no network: everything is string in, string out.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from .attachment_rows import (
    _CAPTION_PREFIXES,
    audio_label,
    caption_attachment_name,
    preview_text,
)

# Characters that must never reach the terminal from message text.
# C0/C1 controls except \n (kept for line splitting), bidi controls,
# zero-width space and BOM.  ZWNJ (200c) and ZWJ (200d) are kept: emoji
# and many scripts need them.
_CLEAN_RE = re.compile(
    "[\x00-\x09\x0b-\x1f\x7f-\x9f\u200b\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]"
)

# A bracketed label at the start of a line, e.g. "[View-once photo: ...]".
_BRACKET_LABEL_RE = re.compile(r"^\[[^\]]+\]")

# Preview cut limit: a preview of at least this many characters counts as cut.
PREVIEW_CUT_LIMIT = 120

# Maximum characters for a link title and for a link path.
TITLE_MAX = 60
PATH_MAX = 30

# Maximum characters for a single text row.
ROW_MAX = 300

_ELLIPSIS = "\u2026"
_LINK_ICON = "\U0001f517"


def is_messenger_label(text: str) -> bool:
    """True for a single-line system label like '[Photo: open in Messenger]'."""
    if "\n" in text:
        return False
    stripped = text.strip()
    return stripped.startswith("[") and stripped.endswith("open in Messenger]")


def quote_text(prefix: str, sender: str, rows: tuple[str, ...]) -> str:
    """Join quote rows into the display string: 'prefix sender: row0[\\nrow1]'."""
    text = f"{prefix} {sender}: {rows[0]}"
    if len(rows) > 1:
        text += "\n" + rows[1]
    return text


def _clean_lines(text: str) -> list[str]:
    """Normalize line endings, strip unsafe characters, drop empty lines."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\t", " ")
    text = _CLEAN_RE.sub("", text)
    lines = [line.strip() for line in text.split("\n")]
    return [line for line in lines if line]


def _is_generated_caption(line: str) -> bool:
    """True when the line is a backend-generated attachment caption."""
    return any(line.startswith(prefix) for prefix in _CAPTION_PREFIXES)


def _attachment_row(lines: list[str], kinds: tuple[str, ...]) -> str:
    """Short label for a quoted message that has attachments."""
    caption = lines[0] if lines else ""
    if len(kinds) > 1:
        if all(kind == "image" for kind in kinds):
            return f"{len(kinds)} photos"
        if all(kind == "video" for kind in kinds):
            return f"{len(kinds)} videos"
        return f"{len(kinds)} attachments"
    kind = kinds[0]
    if kind == "image":
        return "Photo"
    if kind == "video":
        if caption.startswith("Shared a GIF:"):
            return "GIF"
        return "Video"
    if kind == "audio":
        return audio_label(caption_attachment_name(caption))
    # file or other
    if caption.startswith("Shared a file:"):
        return preview_text(caption)
    return "File"


def _parse_url_line(line: str):
    """Parse a line that is entirely one http/https URL; None when not."""
    if not (line.startswith("http://") or line.startswith("https://")):
        return None
    if any(char.isspace() for char in line):
        return None
    try:
        parts = urlsplit(line)
    except ValueError:
        return None
    if not parts.hostname:
        return None
    return parts


def _domain_of(hostname: str) -> str:
    """Domain for display: hostname without a leading 'www.'."""
    if hostname.startswith("www."):
        return hostname[4:]
    return hostname


def _cut_link_row(line: str) -> str:
    """Row for a URL that may be truncated by the 120-char preview cut."""
    scheme_end = line.find("://")
    if scheme_end == -1:
        return f"{_LINK_ICON} Link"
    rest = line[scheme_end + 3:]
    # Find the end of the authority (netloc) part.
    netloc_end = len(rest)
    for char in "/?#":
        pos = rest.find(char)
        if pos != -1 and pos < netloc_end:
            netloc_end = pos
    # A '/' must follow the host for us to show the domain.
    if netloc_end >= len(rest) or rest[netloc_end] != "/":
        return f"{_LINK_ICON} Link"
    host = rest[:netloc_end]
    if "@" in host:
        host = host.rsplit("@", 1)[1]
    if ":" in host:
        host = host.split(":", 1)[0]
    if not host:
        return f"{_LINK_ICON} Link"
    return f"{_LINK_ICON} {_domain_of(host)}/{_ELLIPSIS}"


def _link_row_without_title(parts) -> str:
    """'🔗 domain/path' for a URL line with no title."""
    domain = _domain_of(parts.hostname or "")
    path = parts.path or ""
    if path.endswith("/"):
        path = path[:-1]
    shortened = False
    if len(path) > PATH_MAX:
        path = path[:PATH_MAX]
        shortened = True
    row = f"{_LINK_ICON} {domain}{path}"
    if shortened or parts.query or parts.fragment:
        row += _ELLIPSIS
    return row


def _link_row_with_title(title: str, domain: str, may_be_cut: bool) -> str:
    """'🔗 title · domain' for a URL line followed by a title line."""
    truncated = False
    if len(title) > TITLE_MAX:
        title = title[:TITLE_MAX]
        truncated = True
    if truncated or may_be_cut:
        title += _ELLIPSIS
    return f"{_LINK_ICON} {title} · {domain}"


def _text_row(lines: list[str], may_be_cut: bool) -> str:
    """First line of a plain-text quote, with cut / more-lines markers."""
    row = lines[0]
    if len(lines) > 1:
        row += " " + _ELLIPSIS
    elif may_be_cut:
        row += _ELLIPSIS
    if len(row) > ROW_MAX:
        row = row[: ROW_MAX - 1] + _ELLIPSIS
    return row


def _link_rows(lines: list[str], may_be_cut: bool) -> tuple[str, ...] | None:
    """Detect a link share in the cleaned lines; None when not a link share."""
    if not lines:
        return None
    # Case A: the last line is entirely one URL (no title).
    last = _parse_url_line(lines[-1])
    if last is not None:
        user_lines = lines[:-1]
        if may_be_cut:
            link_row = _cut_link_row(lines[-1])
        else:
            link_row = _link_row_without_title(last)
        if user_lines:
            # User text before a URL is never the cut part of a preview:
            # only " …" for more lines, never the "may be cut" ellipsis.
            return (_text_row(user_lines, False), link_row)
        return (link_row,)
    # Case B: the second-to-last line is a URL and the last line is its title.
    if len(lines) >= 2:
        second_last = _parse_url_line(lines[-2])
        if second_last is not None:
            user_lines = lines[:-2]
            title = lines[-1]
            domain = _domain_of(second_last.hostname or "")
            link_row = _link_row_with_title(title, domain, may_be_cut)
            if user_lines:
                return (_text_row(user_lines, False), link_row)
            return (link_row,)
    return None


def reply_quote_rows(
    text: str,
    *,
    sender: str = "",
    kinds: tuple[str, ...] = (),
    complete: bool = False,
    unsent: bool = False,
) -> tuple[str, ...]:
    """One or two tidy rows summarizing a quoted message for a reply quote.

    ``text`` is the full message text (``complete=True``) or the helper's
    preview cut at 120 characters (``complete=False``; a preview of >= 120
    characters counts as cut).  ``kinds`` holds the attachment kinds of all
    attachments of the loaded quoted message (empty when not loaded).
    """
    # Rule 1: unsent messages.
    if unsent:
        return ("Message unsent",)

    may_be_cut = (not complete) and (len(text) >= PREVIEW_CUT_LIMIT)

    # Rule 2: clean the text.
    lines = _clean_lines(text)

    # Rule 3: attachments with no real caption get a short label.
    if kinds:
        if not lines or (len(lines) == 1 and _is_generated_caption(lines[0])):
            return (_attachment_row(lines, kinds),)
        # A real caption falls through to the text rule below.

    # Rule 4: nothing left, or the placeholder text.
    if not lines or (len(lines) == 1 and lines[0] == "Unavailable message"):
        return ("Message not available",)

    # Rule 5: a lone generated caption without loaded attachments.
    if not kinds and len(lines) == 1 and _is_generated_caption(lines[0]):
        return (preview_text(lines[0]),)

    # Rule 6: link share (never for Meta AI, never behind a bracketed label).
    if (
        sender != "Meta AI"
        and lines
        and not _BRACKET_LABEL_RE.match(lines[0])
    ):
        result = _link_rows(lines, may_be_cut)
        if result is not None:
            return result

    # Rule 7: plain text.
    return (_text_row(lines, may_be_cut),)
