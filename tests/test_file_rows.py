"""File rows, name sanitization, chat-list previews and kind detection."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path

import pytest

from m_tui.app import MessengerApp
from m_tui.attachment_rows import (
    audio_label,
    audio_row_text,
    caption_attachment_name,
    file_row_text,
    file_type_label,
    format_size,
    middle_truncate,
    preview_text,
    safe_file_suggestion,
    sanitize_display_name,
)
from m_tui.media import detect_media_kind, media_cache_key
from m_tui.models import Conversation, Message


# -- pure row builders --------------------------------------------------------


def test_file_row_with_name_type_and_size() -> None:
    row = file_row_text("report.pdf", size_bytes=1_234_567, width=80)
    assert row == "\u25a4 report.pdf   PDF, 1.2 MB   F5 saves"


def test_file_row_without_name() -> None:
    row = file_row_text(None, width=80)
    assert row.startswith("\u25a4 File")
    assert "F5 saves" in row


def test_file_row_size_only_when_known() -> None:
    assert "B" not in file_row_text("notes.txt", size_bytes=0, width=80).replace("TXT", "")
    row = file_row_text("notes.txt", size_bytes=5, width=80)
    assert "5 B" in row


def test_file_row_type_from_extension_upper_case() -> None:
    assert file_type_label("report.pdf") == "PDF"
    assert file_type_label("archive.tar.gz") == "GZ"
    assert file_type_label("noextension") == ""
    assert file_type_label(None) == ""


def test_file_row_fits_narrow_width() -> None:
    row = file_row_text("a-very-long-document-name-that-keeps-going.pdf", size_bytes=10, width=30)
    assert len(row) <= 30
    assert row.endswith("F5 saves") or "F5" in row


def test_long_names_shortened_in_the_middle_keeping_extension() -> None:
    name = "averyveryverylongfilename-with-many-words(report-final).pdf"
    short = middle_truncate(name, 24)
    assert len(short) <= 24
    assert short.endswith(".pdf")
    assert "\u2026" in short


def test_names_are_untrusted_no_markup_no_control_no_bidi() -> None:
    nasty = "rep\x00ort\u202e\u2066[bold]pd\ufefff"
    cleaned = sanitize_display_name(nasty)
    assert "\x00" not in cleaned
    assert "\u202e" not in cleaned
    assert "\u2066" not in cleaned
    assert "\ufeff" not in cleaned
    # Markup characters stay literal text (rows render with markup=False).
    row = file_row_text(cleaned, width=80)
    assert "[bold]" in row


def test_caption_attachment_name() -> None:
    assert caption_attachment_name("Shared a file: report.pdf") == "report.pdf"
    assert caption_attachment_name("Shared an image: pic.jpg") == "pic.jpg"
    assert caption_attachment_name("Shared a GIF: x.gif") == "x.gif"
    assert caption_attachment_name("just some text") is None
    assert caption_attachment_name("Shared a file:") is None


def test_safe_file_suggestion_blocks_traversal() -> None:
    assert safe_file_suggestion("../../etc/passwd") is not None
    suggestion = safe_file_suggestion("../../etc/passwd")
    assert "/" not in suggestion and "\\" not in suggestion
    assert not suggestion.startswith(".")
    assert safe_file_suggestion(None) is None
    assert safe_file_suggestion("..") is None


def test_safe_file_suggestion_long_name_keeps_extension() -> None:
    name = "a" * 196 + ".jpg"
    assert len(name) == 200
    suggestion = safe_file_suggestion(name)
    assert suggestion is not None
    assert len(suggestion) <= 80
    assert suggestion.endswith(".jpg")
    assert "\u2026" in suggestion


def test_audio_label_generic_vs_real() -> None:
    assert audio_label("audio.opus") == "Voice message"
    assert audio_label("audio.m4a") == "Voice message"
    assert audio_label(None) == "Voice message"
    assert audio_label("standup-notes.m4a") == "standup-notes.m4a"


def test_format_size() -> None:
    assert format_size(5) == "5 B"
    assert format_size(2048) == "2.0 KB"
    assert format_size(1_234_567) == "1.2 MB"


def test_audio_row_states() -> None:
    idle = audio_row_text("Voice message", duration=14, position=0, state="idle", width=80)
    assert idle.startswith("\u25b6 Voice message")
    assert "0:14" in idle and "o plays, F5 saves" in idle
    playing = audio_row_text("Voice message", duration=14, position=5, state="playing", width=80)
    assert playing.startswith("\u23f8")
    assert "0:05 / 0:14" in playing
    assert "\u2501" in playing and "\u2578" in playing
    paused = audio_row_text("Voice message", duration=14, position=5, state="paused", width=80)
    assert paused.startswith("\u25b6")
    assert "0:05 / 0:14" in paused  # position kept
    # Bar at most 30 columns and the row never exceeds the width.
    wide = audio_row_text("Voice message", duration=14, position=5, state="playing", width=200)
    bar = wide.split("  ")[2] if wide.count("  ") >= 2 else ""
    assert len(wide) <= 200
    narrow = audio_row_text("Voice message", duration=14, position=5, state="playing", width=28)
    assert len(narrow) <= 28


def test_preview_text_transformations() -> None:
    assert preview_text("Shared a file: x.pdf") == "File: x.pdf"
    assert preview_text("Shared a file: audio.opus") == "Voice message"
    assert preview_text("Shared an image: pic.jpg") == "Photo"
    assert preview_text("Shared a photo: pic.jpg") == "Photo"
    assert preview_text("Shared a video: clip.mp4") == "Video"
    assert preview_text("Shared a GIF: x.gif") == "GIF"
    assert preview_text("Shared an attachment") == "File"
    assert preview_text("see you tomorrow") == "see you tomorrow"
    # Real captions are returned unchanged, even when they start with a
    # generated prefix: multi-line text is never a generated one-liner.
    assert preview_text("Shared a file: x.pdf\nsee page 3") == (
        "Shared a file: x.pdf\nsee page 3"
    )
    assert preview_text("Shared a GIF: x.gif\nreal caption") == (
        "Shared a GIF: x.gif\nreal caption"
    )
    assert preview_text("line one\nline two") == "line one\nline two"


def test_generated_caption_prefixes_cover_gif() -> None:
    from m_tui.media_group import _is_generated_caption

    assert _is_generated_caption("Shared a GIF: x.gif", "gif")
    assert _is_generated_caption("Shared a photo: pic.jpg", "image")
    assert not _is_generated_caption("real caption text", "gif")
    assert not _is_generated_caption("", "gif")


# -- content-based kind detection ---------------------------------------------


def test_detect_media_kind_audioMagics() -> None:
    assert detect_media_kind(b"OggS\x00\x02" + b"\x00" * 32) == "audio"
    assert detect_media_kind(b"ID3\x04\x00" + b"\x00" * 32) == "audio"
    assert detect_media_kind(b"\xff\xfb\x90\x64" + b"\x00" * 32) == "audio"


def test_detect_media_kind_mp4_audio_only_vs_video() -> None:
    # ftyp + only a soun handler box -> audio-only MP4 (M4A voice message).
    soun_only = (
        b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00M4A mp42"
        + b"\x00\x00\x00\x2dhdlr" + b"\x00" * 8 + b"soun" + b"\x00" * 8
    )
    assert detect_media_kind(soun_only) == "audio"
    vide = (
        b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00isom"
        + b"\x00\x00\x00\x2dhdlr" + b"\x00" * 8 + b"vide" + b"\x00" * 8
        + b"\x00\x00\x00\x2dhdlr" + b"\x00" * 8 + b"soun" + b"\x00" * 8
    )
    assert detect_media_kind(vide) == "video"
    # No handler boxes at all keeps the historical video fallback.
    bare = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00isom" + b"\x00" * 32
    assert detect_media_kind(bare) == "video"


pytestmark_media = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe not installed",
)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_detect_real_generated_audio_files(tmp_path: Path) -> None:
    import os

    run_env = os.environ.copy()
    run_env.pop("LD_LIBRARY_PATH", None)

    def gen(args: list[str]) -> Path:
        out = tmp_path / args[-1]
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", *args[:-1], str(out)],
            check=True, capture_output=True, timeout=60, env=run_env,
        )
        return out

    opus = gen(["-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:a", "libopus", "voice.opus"])
    m4a = gen(["-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:a", "aac", "voice.m4a"])
    mp3 = gen(["-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:a", "libmp3lame", "voice.mp3"])
    mp4_video = gen([
        "-f", "lavfi", "-i", "testsrc=s=64x48:r=5:d=1",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", "clip.mp4",
    ])
    assert detect_media_kind(opus.read_bytes()) == "audio"
    assert detect_media_kind(m4a.read_bytes()) == "audio"  # audio-only mp4, not video
    assert detect_media_kind(mp3.read_bytes()) == "audio"
    assert detect_media_kind(mp4_video.read_bytes()) == "video"


# -- UI: document rows in the chat log -----------------------------------------


class _Backend:
    def __init__(self, messages: list[Message]) -> None:
        self.message_data = list(messages)
        self.downloads: list[str] = []

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def conversations(self) -> list[Conversation]:
        return [Conversation("t1", "Ann", "x")]

    async def messages(self, thread_id: str) -> list[Message]:
        return list(self.message_data)

    async def download(self, thread_id: str, attachment_id: str, path: str) -> None:
        self.downloads.append(attachment_id)
        Path(path).write_bytes(b"%PDF-1.4 fake")

    async def send(self, thread_id: str, text: str) -> None:
        pass

    async def reply(self, thread_id: str, message_id: str, text: str) -> None:
        pass

    async def react(self, thread_id: str, message_id: str, emoji: str) -> None:
        pass

    async def unsend(self, thread_id: str, message_id: str) -> None:
        pass

    async def send_attachment(self, thread_id: str, path: str, *, image: bool) -> None:
        pass


def _doc(message_id: str, name: str, *, text: str | None = None, size: int = 0) -> Message:
    return Message(
        sender="Ann",
        text=text if text is not None else f"Shared a file: {name}",
        id=message_id,
        attachment_id=f"att-{message_id}",
        attachment_kind="file",
        attachment_size=size,
    )


async def _until(pilot, predicate, timeout: float = 10.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause(0.05)
            await asyncio.sleep(0.01)


def _log_text(app: MessengerApp) -> str:
    view = app.query_one("#conversation")
    parts: list[str] = []

    def walk(widget) -> None:
        content = getattr(widget, "content", None)
        if content is not None:
            parts.append(getattr(content, "plain", str(content)))
        for child in widget.children:
            walk(child)

    walk(view)
    return "\n".join(parts)


async def test_document_shows_one_row_with_name(tmp_path) -> None:
    messages = [_doc("d1", "report.pdf", size=1_234_567)]
    app = MessengerApp(_Backend(messages), demo=True, inline_audio_output="null")
    app.AUTO_REFRESH_SECONDS = 60.0
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause(0.1)
        await app._open_conversation("t1")
        await _until(pilot, lambda: app._conversation_state.rendered_thread_id == "t1")
        await pilot.pause(0.3)
        text = _log_text(app)
        assert "\u25a4 report.pdf" in text
        assert "PDF, 1.2 MB" in text
        assert "F5 saves" in text
        # No generated caption and no doubled line.
        assert "Shared a file:" not in text
        assert text.count("report.pdf") == 1
        # Documents are never downloaded automatically.
        key = media_cache_key("t1", "att-d1")
        assert key not in app._media_state.media_ready


async def test_real_text_with_file_still_shows(tmp_path) -> None:
    messages = [_doc("d1", "report.pdf", text="See page 3 of the report")]
    app = MessengerApp(_Backend(messages), demo=True, inline_audio_output="null")
    app.AUTO_REFRESH_SECONDS = 60.0
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause(0.1)
        await app._open_conversation("t1")
        await _until(pilot, lambda: app._conversation_state.rendered_thread_id == "t1")
        await pilot.pause(0.3)
        text = _log_text(app)
        assert "See page 3 of the report" in text
        assert "\u25a4" in text


async def test_o_on_document_says_press_f5(tmp_path) -> None:
    messages = [_doc("d1", "report.pdf")]
    app = MessengerApp(_Backend(messages), demo=True, inline_audio_output="null")
    app.AUTO_REFRESH_SECONDS = 60.0
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause(0.1)
        await app._open_conversation("t1")
        await _until(pilot, lambda: app._conversation_state.rendered_thread_id == "t1")
        await pilot.pause(0.3)
        key = ("d1", "att-d1", 0)
        app._handle_message_click(key, 0)
        await pilot.pause(0.2)
        await app._controllers.viewer._open_selected_media()
        await pilot.pause(0.2)
        # The status line carries the hint.
        from textual.widgets import Static

        status_text = ""
        for widget in app.query(Static):
            content = getattr(widget, "content", None)
            if content is not None and "F5" in getattr(content, "plain", ""):
                status_text = content.plain
        assert "Press F5 to save this file." in status_text


async def test_f5_save_dialog_suggests_real_name(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    downloads = home / "Downloads"
    downloads.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("XDG_DOWNLOAD_DIR", raising=False)
    messages = [_doc("d1", "report.pdf")]
    app = MessengerApp(_Backend(messages), demo=True, inline_audio_output="null")
    app.AUTO_REFRESH_SECONDS = 60.0
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause(0.1)
        await app._open_conversation("t1")
        await _until(pilot, lambda: app._conversation_state.rendered_thread_id == "t1")
        await pilot.pause(0.3)
        key = ("d1", "att-d1", 0)
        app._handle_message_click(key, 0)
        await pilot.pause(0.2)
        await app.action_save_attachment()
        await _until(pilot, lambda: app._lifecycle.modal_depth > 0)
        from textual.widgets import Input

        path_input = app.screen.query_one("#path", Input)
        assert path_input.value == "~/Downloads/report.pdf"
