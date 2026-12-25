"""Unit tests for m_tui/reply_text.py — tidy quote rows for reply previews.

All data is invented (example.com / example.org).  No network, no Textual.
"""

from __future__ import annotations

import re

import pytest

from m_tui.reply_text import (
    PREVIEW_CUT_LIMIT,
    is_messenger_label,
    quote_text,
    reply_quote_rows,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# C0/C1 controls that must never appear in a row (newline excluded: rows
# must not contain it either, but it is checked separately).
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _rows(
    text: str,
    *,
    sender: str = "",
    kinds: tuple[str, ...] = (),
    complete: bool = False,
    unsent: bool = False,
) -> tuple[str, ...]:
    return reply_quote_rows(
        text, sender=sender, kinds=kinds, complete=complete, unsent=unsent
    )


# ---------------------------------------------------------------------------
# Link shares
# ---------------------------------------------------------------------------


def test_link_without_title() -> None:
    assert _rows("https://example.com/path") == ("🔗 example.com/path",)


def test_link_without_title_root() -> None:
    assert _rows("https://example.com/") == ("🔗 example.com",)
    assert _rows("https://example.com") == ("🔗 example.com",)


def test_link_with_title() -> None:
    assert _rows("https://example.com/path\nSome Title") == (
        "🔗 Some Title · example.com",
    )


def test_link_with_user_text() -> None:
    assert _rows("Check this out\nhttps://example.com/path") == (
        "Check this out",
        "🔗 example.com/path",
    )


def test_link_with_user_text_and_title() -> None:
    assert _rows("Check this out\nhttps://example.com/path\nSome Title") == (
        "Check this out",
        "🔗 Some Title · example.com",
    )


def test_link_with_several_user_text_lines() -> None:
    assert _rows("Line one\nLine two\nhttps://example.com/path") == (
        "Line one …",
        "🔗 example.com/path",
    )


def test_link_www_removed() -> None:
    assert _rows("https://www.example.com/path") == ("🔗 example.com/path",)
    assert _rows("https://www.example.com/path\nTitle") == (
        "🔗 Title · example.com",
    )


def test_link_credentials_and_port_not_shown() -> None:
    assert _rows("https://user:pass@example.com:8080/path") == (
        "🔗 example.com/path",
    )
    assert _rows("https://user:pass@www.example.com:8080/path\nT") == (
        "🔗 T · example.com",
    )


def test_link_query_left_out_shows_ellipsis() -> None:
    assert _rows("https://example.com/path?query=1") == (
        "🔗 example.com/path…",
    )
    assert _rows("https://example.com/path#frag") == (
        "🔗 example.com/path…",
    )


def test_link_long_path_cut() -> None:
    rows = _rows("https://example.com/very/long/path/that/exceeds/thirty/characters")
    assert rows == ("🔗 example.com/very/long/path/that/exceeds/t…",)
    # The path portion (after the domain) is at most 30 chars + ellipsis.
    path_part = rows[0].split("example.com", 1)[1]
    assert len(path_part) <= 31  # 30 chars + "…"


def test_link_cut_preview_url_cut_after_host() -> None:
    # Exactly 120 characters: the URL is cut inside its path.
    text = "https://example.com/" + "a" * 100
    assert len(text) == 120
    assert _rows(text) == ("🔗 example.com/…",)


def test_link_cut_preview_url_cut_inside_host() -> None:
    # Exactly 120 characters: the URL is cut inside the host, no '/' follows.
    text = "https://exam" + "a" * 108
    assert len(text) == 120
    assert _rows(text) == ("🔗 Link",)


def test_link_cut_preview_title_cut() -> None:
    # Exactly 120 characters: URL complete, title truncated by the cut.
    text = "https://example.com\n" + "T" * 100
    assert len(text) == 120
    rows = _rows(text)
    assert len(rows) == 1
    assert rows[0].startswith("🔗 ")
    assert rows[0].endswith(" · example.com")
    title_part = rows[0][len("🔗 "): -len(" · example.com")]
    assert title_part.endswith("…")


def test_user_text_before_cut_url_gets_no_cut_ellipsis() -> None:
    # The preview is cut (>= 120 chars), but user text before a URL line is
    # never the cut part: it must not get the "may be cut" ellipsis.
    user_text = "A" * 100
    url = "https://example.com/" + "b" * 30
    text = f"{user_text}\n{url}"
    assert len(text) >= PREVIEW_CUT_LIMIT
    rows = _rows(text)
    assert rows[0] == user_text
    assert not rows[0].endswith("…")
    assert rows[1].startswith("🔗 ")


def test_user_text_before_url_with_title_gets_no_cut_ellipsis() -> None:
    # Same for a URL with a title line: user text before it is not cut.
    user_text = "B" * 100
    text = f"{user_text}\nhttps://example.com\n" + "T" * 10
    assert len(text) >= PREVIEW_CUT_LIMIT
    rows = _rows(text)
    assert rows[0] == user_text
    assert not rows[0].endswith("…")
    assert rows[1].startswith("🔗 ")


def test_link_very_long_title() -> None:
    title = "T" * 100
    rows = _rows(f"https://example.com\n{title}", complete=True)
    assert rows == ("🔗 " + "T" * 60 + "… · example.com",)


def test_link_complete_over_120_gives_full_title_and_domain() -> None:
    user_text = (
        "This is a longer user text that pushes the total well over 120 "
        "characters when combined with the URL and the title line below."
    )
    text = f"{user_text}\nhttps://example.com/path\nSome Title"
    assert len(text) > 120
    rows = _rows(text, complete=True)
    assert rows == (
        user_text,
        "🔗 Some Title · example.com",
    )


def test_url_inside_sentence_stays_text() -> None:
    rows = _rows("Check out https://example.com/path for details")
    assert rows == ("Check out https://example.com/path for details",)


def test_url_line_followed_by_two_text_lines_stays_text() -> None:
    rows = _rows("https://example.com/path\nLine one\nLine two")
    assert rows == ("https://example.com/path …",)


def test_link_vietnamese_user_text_and_title() -> None:
    rows = _rows("Xem cái này\nhttps://example.com/path\nTiêu đề tiếng Việt")
    assert rows == (
        "Xem cái này",
        "🔗 Tiêu đề tiếng Việt · example.com",
    )


def test_link_http_scheme() -> None:
    assert _rows("http://example.org/page") == ("🔗 example.org/page",)


# ---------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------


def test_one_photo() -> None:
    assert _rows("Shared a photo: mockup.png", kinds=("image",)) == ("Photo",)


def test_two_photos() -> None:
    assert _rows("Shared a photo: mockup.png", kinds=("image", "image")) == (
        "2 photos",
    )


def test_three_photos() -> None:
    assert _rows("", kinds=("image", "image", "image")) == ("3 photos",)


def test_ten_photos() -> None:
    assert _rows("", kinds=("image",) * 10) == ("10 photos",)


def test_two_videos() -> None:
    assert _rows("Shared a video: demo.mp4", kinds=("video", "video")) == (
        "2 videos",
    )


def test_mixed_kinds() -> None:
    assert _rows("", kinds=("image", "video", "file")) == ("3 attachments",)
    assert _rows("", kinds=("image", "file")) == ("2 attachments",)


def test_photo_with_real_caption() -> None:
    assert _rows("Sunset at the beach", kinds=("image",)) == (
        "Sunset at the beach",
    )


def test_gif() -> None:
    assert _rows("Shared a GIF: flow.gif", kinds=("video",)) == ("GIF",)


def test_video_not_gif() -> None:
    assert _rows("Shared a video: demo.mp4", kinds=("video",)) == ("Video",)


def test_audio_generic_name() -> None:
    assert _rows("Shared a file: audio.opus", kinds=("audio",)) == (
        "Voice message",
    )


def test_audio_real_name() -> None:
    assert _rows("Shared a file: song.mp3", kinds=("audio",)) == ("song.mp3",)


def test_file_with_name() -> None:
    assert _rows("Shared a file: report.pdf", kinds=("file",)) == (
        "File: report.pdf",
    )


def test_file_without_name() -> None:
    assert _rows("Shared an attachment", kinds=("file",)) == ("File",)
    assert _rows("", kinds=("file",)) == ("File",)


def test_attachment_empty_text() -> None:
    assert _rows("", kinds=("image",)) == ("Photo",)
    assert _rows("", kinds=("video",)) == ("Video",)


# ---------------------------------------------------------------------------
# Messenger system labels
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "label",
    [
        "[View-once photo: open in Messenger]",
        "[View-once video: open in Messenger]",
        "[View-once message: open in Messenger]",
        "[Replay photo: open in Messenger]",
        "[Photo: open in Messenger]",
        "[Unsupported message: open in Messenger]",
        "[Meta AI reply: open in Messenger]",
    ],
)
def test_messenger_labels_pass_through(label: str) -> None:
    assert is_messenger_label(label)
    assert _rows(label) == (label,)


def test_is_messenger_label_rejects_non_labels() -> None:
    assert not is_messenger_label("Hello")
    assert not is_messenger_label("[Location] Some Place")
    assert not is_messenger_label("[Photo: open in Messenger]\nsecond line")
    assert not is_messenger_label("[]")


def test_location_label() -> None:
    assert _rows("[Location] Some Place") == ("[Location] Some Place",)


def test_location_multiline() -> None:
    assert _rows("[Location] Some Place\nSecond line") == (
        "[Location] Some Place …",
    )


def test_bracketed_label_prevents_link_detection() -> None:
    # A bracketed first line means rule 6 (link share) is skipped.
    rows = _rows("[Photo: open in Messenger]\nhttps://example.com")
    assert rows == ("[Photo: open in Messenger] …",)


# ---------------------------------------------------------------------------
# Meta AI
# ---------------------------------------------------------------------------


def test_meta_ai_multiline_answer() -> None:
    rows = _rows("Line one\nLine two\nLine three", sender="Meta AI")
    assert rows == ("Line one …",)


def test_meta_ai_answer_ending_in_url() -> None:
    # Meta AI answers never become link shares, even ending in a URL.
    rows = _rows("Here is a link\nhttps://example.com", sender="Meta AI")
    assert rows == ("Here is a link …",)


def test_meta_ai_single_url() -> None:
    rows = _rows("https://example.com", sender="Meta AI")
    assert rows == ("https://example.com",)


# ---------------------------------------------------------------------------
# Plain text
# ---------------------------------------------------------------------------


def test_emoji_only() -> None:
    assert _rows("👍") == ("👍",)


def test_zwj_emoji_kept_intact() -> None:
    family = "👨\u200d👩\u200d👧\u200d👦"
    rows = _rows(family)
    assert rows == (family,)
    assert "\u200d" in rows[0]


def test_unsent() -> None:
    assert _rows("anything", unsent=True) == ("Message unsent",)
    assert _rows("", unsent=True) == ("Message unsent",)


def test_empty_text() -> None:
    assert _rows("") == ("Message not available",)


def test_unavailable_message() -> None:
    assert _rows("Unavailable message") == ("Message not available",)


def test_control_and_bidi_characters_stripped() -> None:
    rows = _rows("Hello\x00\x08World\u200e\u202e\ufeff!")
    assert rows == ("HelloWorld!",)


def test_crlf_normalized() -> None:
    rows = _rows("Line one\r\nLine two\rLine three")
    assert rows == ("Line one …",)


def test_tab_replaced_with_space() -> None:
    rows = _rows("Hello\tWorld")
    assert rows == ("Hello World",)


def test_single_line_cut_preview_gets_ellipsis() -> None:
    text = "a" * 120
    assert _rows(text) == ("a" * 120 + "…",)


def test_single_line_complete_no_ellipsis() -> None:
    text = "a" * 120
    assert _rows(text, complete=True) == ("a" * 120,)


def test_multi_line_first_line_with_ellipsis() -> None:
    rows = _rows("First line\nSecond line\nThird line")
    assert rows == ("First line …",)


def test_row_bounded_to_300() -> None:
    text = "x" * 500
    rows = _rows(text, complete=True)
    assert len(rows[0]) <= 300


def test_row_cut_at_300_ends_with_ellipsis() -> None:
    text = "x" * 500
    rows = _rows(text, complete=True)
    assert len(rows[0]) == 300
    assert rows[0].endswith("…")
    assert rows[0][:299] == "x" * 299


def test_generated_caption_without_kinds() -> None:
    assert _rows("Shared a photo: mockup.png") == ("Photo",)
    assert _rows("Shared a video: demo.mp4") == ("Video",)
    assert _rows("Shared a GIF: flow.gif") == ("GIF",)
    assert _rows("Shared an attachment") == ("File",)


# ---------------------------------------------------------------------------
# quote_text and is_messenger_label
# ---------------------------------------------------------------------------


def test_quote_text_single_row() -> None:
    assert quote_text("Reply to", "Ann", ("Photo",)) == "Reply to Ann: Photo"


def test_quote_text_two_rows() -> None:
    assert quote_text("Reply to", "Ann", ("Check this", "🔗 example.com")) == (
        "Reply to Ann: Check this\n🔗 example.com"
    )


def test_quote_text_empty_sender() -> None:
    assert quote_text("Reply to", "", ("Photo",)) == "Reply to : Photo"


# ---------------------------------------------------------------------------
# Invariant check over all inputs
# ---------------------------------------------------------------------------

# Every input used anywhere in this file, as (text, kwargs) tuples.
_ALL_INPUTS: list[tuple[str, dict]] = [
    # links
    ("https://example.com/path", {}),
    ("https://example.com/", {}),
    ("https://example.com", {}),
    ("https://example.com/path\nSome Title", {}),
    ("Check this out\nhttps://example.com/path", {}),
    ("Check this out\nhttps://example.com/path\nSome Title", {}),
    ("Line one\nLine two\nhttps://example.com/path", {}),
    ("https://www.example.com/path", {}),
    ("https://www.example.com/path\nTitle", {}),
    ("https://user:pass@example.com:8080/path", {}),
    ("https://user:pass@www.example.com:8080/path\nT", {}),
    ("https://example.com/path?query=1", {}),
    ("https://example.com/path#frag", {}),
    ("https://example.com/very/long/path/that/exceeds/thirty/characters", {}),
    ("https://example.com/" + "a" * 100, {}),
    ("https://exam" + "a" * 108, {}),
    ("https://example.com\n" + "T" * 100, {}),
    ("https://example.com\n" + "T" * 100, {"complete": True}),
    ("http://example.org/page", {}),
    ("Xem cái này\nhttps://example.com/path\nTiêu đề tiếng Việt", {}),
    ("Check out https://example.com/path for details", {}),
    ("https://example.com/path\nLine one\nLine two", {}),
    (
        "This is a longer user text that pushes the total well over 120 "
        "characters when combined with the URL and the title line below."
        "\nhttps://example.com/path\nSome Title",
        {"complete": True},
    ),
    # attachments
    ("Shared a photo: mockup.png", {"kinds": ("image",)}),
    ("Shared a photo: mockup.png", {"kinds": ("image", "image")}),
    ("", {"kinds": ("image", "image", "image")}),
    ("", {"kinds": ("image",) * 10}),
    ("Shared a video: demo.mp4", {"kinds": ("video", "video")}),
    ("", {"kinds": ("image", "video", "file")}),
    ("", {"kinds": ("image", "file")}),
    ("Sunset at the beach", {"kinds": ("image",)}),
    ("Shared a GIF: flow.gif", {"kinds": ("video",)}),
    ("Shared a video: demo.mp4", {"kinds": ("video",)}),
    ("Shared a file: audio.opus", {"kinds": ("audio",)}),
    ("Shared a file: song.mp3", {"kinds": ("audio",)}),
    ("Shared a file: report.pdf", {"kinds": ("file",)}),
    ("Shared an attachment", {"kinds": ("file",)}),
    ("", {"kinds": ("file",)}),
    ("", {"kinds": ("image",)}),
    ("", {"kinds": ("video",)}),
    # labels
    ("[View-once photo: open in Messenger]", {}),
    ("[View-once video: open in Messenger]", {}),
    ("[View-once message: open in Messenger]", {}),
    ("[Replay photo: open in Messenger]", {}),
    ("[Photo: open in Messenger]", {}),
    ("[Unsupported message: open in Messenger]", {}),
    ("[Meta AI reply: open in Messenger]", {}),
    ("[Location] Some Place", {}),
    ("[Location] Some Place\nSecond line", {}),
    ("[Photo: open in Messenger]\nhttps://example.com", {}),
    # Meta AI
    ("Line one\nLine two\nLine three", {"sender": "Meta AI"}),
    ("Here is a link\nhttps://example.com", {"sender": "Meta AI"}),
    ("https://example.com", {"sender": "Meta AI"}),
    # plain text
    ("👍", {}),
    ("👨\u200d👩\u200d👧\u200d👦", {}),
    ("anything", {"unsent": True}),
    ("", {"unsent": True}),
    ("", {}),
    ("Unavailable message", {}),
    ("Hello\x00\x08World\u200e\u202e\ufeff!", {}),
    ("Line one\r\nLine two\rLine three", {}),
    ("Hello\tWorld", {}),
    ("a" * 120, {}),
    ("a" * 120, {"complete": True}),
    ("First line\nSecond line\nThird line", {}),
    ("x" * 500, {"complete": True}),
    ("Shared a photo: mockup.png", {}),
    ("Shared a video: demo.mp4", {}),
    ("Shared a GIF: flow.gif", {}),
    ("Shared an attachment", {}),
]


@pytest.mark.parametrize(
    "text,kwargs",
    _ALL_INPUTS,
    ids=lambda p: (p[:40] + "…") if isinstance(p, str) and len(p) > 40 else str(p),
)
def test_rows_invariants(text: str, kwargs: dict) -> None:
    """Every result has 1-2 non-empty rows, no newline, no control chars."""
    rows = reply_quote_rows(text, **kwargs)
    assert 1 <= len(rows) <= 2, f"expected 1-2 rows, got {len(rows)}: {rows!r}"
    for row in rows:
        assert row, f"empty row in {rows!r}"
        assert "\n" not in row, f"newline in row {row!r}"
        assert "\r" not in row, f"CR in row {row!r}"
        assert not _CONTROL_RE.search(row), f"control char in row {row!r}"
