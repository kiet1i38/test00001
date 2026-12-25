"""Pytest conversion of the original media acceptance script.

All original checks are retained.  The former ``video plays, chat intact``
check now asserts inline playback and explicitly verifies that the app was not
suspended.
"""

from __future__ import annotations

import asyncio
import copy
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from PIL import Image, ImageDraw
from textual.widgets import Input, Static

from m_tui.app import ConversationView, MessageWidget, MessengerApp
from m_tui.media import media_cache_path
from m_tui.media_viewer import MediaViewer
from m_tui.models import Conversation, Message, Reaction


pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe not installed",
)


def _run(args: list[str]) -> None:
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    subprocess.run(args, check=True, capture_output=True, timeout=120, env=env)


@pytest.fixture(scope="module")
def acceptance_media(tmp_path_factory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("media-acceptance")
    photo = root / "photo.jpg"
    image = Image.new("RGB", (4000, 3000), "navy")
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 2000, 1500), fill="orange")
    draw.ellipse((1500, 1000, 2500, 2000), fill="white")
    exif = Image.Exif()
    exif[0x112] = 6
    image.save(photo, exif=exif)
    video = root / "video-12s.mp4"
    _run([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=duration=12:size=1280x720:rate=30",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", str(video),
    ])
    gif = root / "animation.gif"
    _run([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=duration=1:size=64x48:rate=10",
        "-loop", "0", str(gif),
    ])
    bad = root / "bad.txt"
    bad.write_text("not an image", encoding="utf-8")
    return {"photo": photo, "video": video, "gif": gif, "bad": bad}


def _message(identifier: str, text: str = "", **kwargs) -> Message:
    return Message(sender=kwargs.pop("sender", "Ann"), text=text, id=identifier, **kwargs)


class _AcceptanceBackend:
    def __init__(self, media: dict[str, Path]) -> None:
        self.media = media
        self.downloads: list[str] = []
        self.messages_by_thread = {
            "t1": (
                [_message(f"old-{i}", f"old {i}") for i in range(12)]
                + [_message("mt", "Shared an image: image-1", attachment_id="top", attachment_kind="image")]
                + [_message(f"line-{i}", f"line {i}") for i in range(40)]
                + [
                    _message("al", "Shared an image: image-2", attachment_id="a1", attachment_kind="image"),
                    _message("al", "Shared an image: image-3", attachment_id="a2", attachment_kind="image"),
                    _message("mb", "Shared an image: image-9", attachment_id="bad", attachment_kind="image"),
                    _message("mg", "Shared a file: g.gif", attachment_id="gif", attachment_kind="video"),
                    _message("mo", "my caption", sender="You", from_me=True, attachment_id="own", attachment_kind="image"),
                    _message("mv", "Shared a file: video-abc-1.mp4", attachment_id="vid", attachment_kind="video", attachment_size=media["video"].stat().st_size),
                    _message("mh", "heart me", reactions=[Reaction("❤", 1)]),
                ]
            ),
            "t2": [_message("b1", "hi")],
        }
        self.attachments = {
            "top": media["photo"], "a1": media["photo"], "a2": media["photo"],
            "own": media["photo"], "bad": media["bad"], "gif": media["gif"],
            "vid": media["video"],
        }

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def conversations(self) -> list[Conversation]:
        return [Conversation("t1", "Ann", "x"), Conversation("t2", "Bob", "y")]

    async def messages(self, thread_id: str) -> list[Message]:
        return copy.deepcopy(self.messages_by_thread.get(thread_id, []))

    async def download(self, thread_id: str, attachment_id: str, path: str) -> None:
        self.downloads.append(attachment_id)
        await asyncio.sleep(0.01)
        shutil.copyfile(self.attachments[attachment_id], path)

    async def send(self, thread_id: str, text: str) -> None:
        self.messages_by_thread[thread_id].append(_message(f"sent-{len(text)}", text, sender="You", from_me=True))

    async def reply(self, thread_id: str, message_id: str, text: str) -> None:
        await self.send(thread_id, text)

    async def react(self, thread_id: str, message_id: str, emoji: str) -> None:
        pass

    async def unsend(self, thread_id: str, message_id: str) -> None:
        pass

    async def send_attachment(self, thread_id: str, path: str, *, image: bool) -> None:
        pass


async def _until(pilot, predicate, timeout: float = 20.0) -> bool:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause(0.05)
            await asyncio.sleep(0.01)
    return True


def _widgets(app: MessengerApp, identifier: str) -> list[MessageWidget]:
    return [widget for widget in app.query(MessageWidget) if widget.message_id == identifier]


def _images(app: MessengerApp, identifier: str) -> list:
    return [
        widget._image_widget
        for widget in _widgets(app, identifier)
        if widget._image_widget is not None
        and widget._image_widget.is_mounted
        and widget._image_widget.region.width > 0
        and widget._image_widget.region.height > 0
    ]


def _text(app: MessengerApp, identifier: str) -> str:
    values: list[str] = []
    for widget in _widgets(app, identifier):
        for static in widget.query(Static):
            content = static.content
            values.append(content.plain if hasattr(content, "plain") else str(content))
    return " ".join(values)


async def test_media_acceptance_all_original_checks(acceptance_media, tmp_path):
    backend = _AcceptanceBackend(acceptance_media)
    app = MessengerApp(backend, demo=True, inline_audio_output="null")
    app.AUTO_REFRESH_SECONDS = 60.0
    async with app.run_test(size=(120, 40)) as pilot:
        view = app.query_one("#conversation", ConversationView)
        await pilot.pause(0.2)
        await app._open_conversation("t1")
        await pilot.pause()  # Finish initial layout before requesting the top row.
        view.release_anchor()
        view.scroll_to(y=0, animate=False)
        await _until(pilot, lambda: bool(_images(app, "mt")))
        assert _images(app, "mt")
        view.release_anchor()
        view.scroll_to(y=max(0, app._view_region(_widgets(app, "al")[0]).y - 5), animate=False)
        await _until(
            pilot,
            lambda: len(_images(app, "al")) == 2
            and "fail" in _text(app, "mb").lower(),
        )
        view.release_anchor()
        view.scroll_to(y=max(0, app._view_region(_widgets(app, "mo")[0]).y - 5), animate=False)
        await _until(pilot, lambda: bool(_images(app, "mo")))
        photo_region = _images(app, "mo")[0].region
        assert photo_region.height <= 16 and photo_region.width > 0
        photo_pixels = _widgets(app, "mo")[0]._media_image
        assert photo_pixels.size[1] > photo_pixels.size[0]
        # Decoded near the shown size (cells x real cell pixels + headroom),
        # not at the old 1280x960 floor: at least the shown pixel height and
        # at most the inline decode box.
        from textual_image._terminal import get_cell_size

        from m_tui.media import inline_image_max_px

        shown_height_px = photo_region.height * get_cell_size().height
        assert shown_height_px <= photo_pixels.size[1] <= inline_image_max_px()[1]
        view.release_anchor()
        view.scroll_to(y=max(0, app._view_region(_widgets(app, "mv")[0]).y - 5), animate=False)
        await _until(
            pilot,
            lambda: all(_images(app, i) for i in ("mo", "mv")),
        )
        await pilot.pause(0.3)
        assert "top" in backend.downloads
        assert len(backend.downloads) == len(set(backend.downloads))
        assert "Shared" not in _text(app, "mv") + _text(app, "al") + _text(app, "mg")
        assert "my caption" in _text(app, "mo")
        assert "0:12" in _text(app, "mv")
        assert "GIF" in _text(app, "mg")
        assert "❤\ufe0f" in _text(app, "mh")
        view.scroll_to(y=view.max_scroll_y, animate=False)
        await pilot.pause(0.3)
        assert view.max_scroll_y - view.scroll_y <= 1

        composer = app.query_one("#composer", Input)
        composer.value = "draft"
        before = [_images(app, i)[0] for i in ("mo", "mv")]
        composer.focus()
        await pilot.press("up")
        await pilot.press("up")
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "mv"
        assert before == [_images(app, i)[0] for i in ("mo", "mv")]
        scroll_before = view.scroll_y
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        await _until(pilot, lambda: player.widget.frames_displayed >= 2)
        assert app._conversation_state.rendered_thread_id == "t1"
        assert composer.value == "draft"
        assert app._selection_state.message_cursor_id == "mv"
        assert app.focused is view
        assert player.widget.is_mounted
        assert abs(view.scroll_y - scroll_before) <= 1
        assert "o pause" in player.hint_text

        # The original photo and GIF checks still use o; opening the photo
        # modal pauses the inline video, and starting the GIF replaces it.
        await pilot.press("up")
        await pilot.press("o")
        await _until(pilot, lambda: isinstance(app.screen, MediaViewer))
        assert player.paused
        await pilot.press("escape")
        await _until(pilot, lambda: not isinstance(app.screen, MediaViewer))
        assert app._selection_state.message_cursor_id == "mo"
        assert app.focused is view
        await pilot.press("up")
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not player and app._inline_player is not None)
        gif_player = app._inline_player
        assert gif_player.loop
        assert gif_player.audio is None
        assert "-stream_loop" in gif_player.reader.args
        assert player.stopped
        await pilot.press("escape")
        await _until(pilot, lambda: app._inline_player is None)

        view.scroll_to(y=20, animate=False)
        await pilot.pause(0.2)
        scroll_before = view.scroll_y
        backend.messages_by_thread["t1"].append(_message("new", "new msg"))
        await app._load_messages("t1", preserve_scroll=True)
        await pilot.pause(0.2)
        assert view.scroll_y == scroll_before
        view.scroll_end(animate=False)
        await pilot.pause(0.2)
        backend.messages_by_thread["t1"].append(_message("new2", "newer"))
        await app._load_messages("t1", preserve_scroll=True)
        await pilot.pause(0.2)
        assert view.max_scroll_y - view.scroll_y <= 1

        backend.messages_by_thread["t1"] = [
            _message("mo", "", sender="You", from_me=True, unsent=True)
            if message.id == "mo" else message
            for message in backend.messages_by_thread["t1"]
        ]
        cached = media_cache_path("t1", "own")
        existed = cached.exists()
        await app._load_messages("t1", preserve_scroll=True)
        await pilot.pause(0.2)
        assert existed and not cached.exists()
        assert not _images(app, "mo")

    # A fresh app reuses the on-disk media instead of downloading it again.
    backend2 = _AcceptanceBackend(acceptance_media)
    app2 = MessengerApp(backend2, demo=True, inline_audio_output="null")
    app2.AUTO_REFRESH_SECONDS = 60.0
    async with app2.run_test(size=(120, 40)) as pilot:
        await pilot.pause(0.2)
        await app2._open_conversation("t1")
        await _until(pilot, lambda: bool(_images(app2, "mv")))
        assert "vid" not in backend2.downloads
        view2 = app2.query_one("#conversation", ConversationView)
        view2.release_anchor()
        view2.scroll_to(y=0, animate=False)
        await _until(pilot, lambda: bool(_images(app2, "mt")))
        assert "top" not in backend2.downloads
