"""Pilot tests for reply thumbnails and jump-to-original in the real app.

Modelled on tests/test_reply_preview.py and tests/test_media_culling.py:
fake backend, ``app.run_test``, generated pictures with distinct colours,
invented names and texts, and waits on conditions instead of fixed sleeps.
All data is invented.
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path

import pytest
from PIL import Image as PILImage
from textual.widgets import Input, Static

import m_tui.app as app_module
from m_tui.app import ConversationView, MediaGroup, MessageWidget, MessengerApp
from m_tui.media import media_cache_key
from m_tui.reply_text import is_messenger_label
from m_tui.models import Conversation, Message, ReplyTo
from m_tui.view_once import VIEW_ONCE_PHOTO_PRESS_LABEL


# ----------------------------------------------------------------------
# Fakes
# ----------------------------------------------------------------------


class _Backend:
    def __init__(
        self,
        messages: dict[str, list[Message]],
        attachments: dict[tuple[str, str], Path],
    ) -> None:
        self.message_data = messages
        self.attachments = attachments
        self.downloads: list[tuple[str, str]] = []
        self.download_gate: asyncio.Event | None = None
        self.download_error: Exception | None = None
        self.history_calls: list[str] = []

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def conversations(self) -> list[Conversation]:
        return [Conversation(t, t, "") for t in self.message_data]

    async def messages(self, thread_id: str) -> list[Message]:
        return list(self.message_data.get(thread_id, []))

    async def download(self, thread_id: str, attachment_id: str, path: str) -> None:
        self.downloads.append((thread_id, attachment_id))
        if self.download_gate is not None:
            await self.download_gate.wait()
        if self.download_error is not None:
            raise self.download_error
        await asyncio.sleep(0)
        shutil.copyfile(self.attachments[(thread_id, attachment_id)], path)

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

    async def load_history(self, thread_id: str):
        self.history_calls.append(thread_id)
        from m_tui.models import HistoryResult

        return HistoryResult(status="end")


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------


def _png(path: Path, size: tuple[int, int] = (64, 48), color=(40, 80, 120)) -> Path:
    PILImage.new("RGB", size, color).save(path, format="PNG")
    return path


def _gif(path: Path, size: tuple[int, int] = (64, 48), color=(200, 40, 40)) -> Path:
    frames = [
        PILImage.new("RGB", size, color),
        PILImage.new("RGB", size, (color[0] // 2, color[1] // 2, color[2] // 2)),
    ]
    frames[0].save(
        path, format="GIF", save_all=True, append_images=frames[1:], duration=100, loop=0
    )
    return path


def _mp4(path: Path, size: str = "320x240", color: str = "red") -> Path:
    import os

    env = dict(os.environ)
    env.pop("LD_LIBRARY_PATH", None)
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color=c={color}:size={size}:duration=1:rate=10",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=60,
        env=env,
    )
    return path


def _photo(
    message_id: str,
    attachment_id: str,
    path: Path,
    *,
    reply_to: ReplyTo | None = None,
    sender: str = "Ann",
    text: str | None = None,
    kind: str = "image",
    unsent: bool = False,
    timestamp_ms: int = 0,
    width: int = 0,
    height: int = 0,
) -> Message:
    return Message(
        sender=sender,
        text=text if text is not None else f"Shared an image: {path.name}",
        id=message_id,
        attachment_id=attachment_id,
        attachment_kind=kind,
        attachment_size=path.stat().st_size if path.exists() else 0,
        attachment_width=width,
        attachment_height=height,
        reply_to=reply_to,
        unsent=unsent,
        timestamp_ms=timestamp_ms,
    )


def _text_msg(
    message_id: str,
    text: str,
    *,
    sender: str = "Ann",
    reply_to: ReplyTo | None = None,
    unsent: bool = False,
) -> Message:
    return Message(
        sender=sender,
        text=text,
        id=message_id,
        reply_to=reply_to,
        unsent=unsent,
    )


def _app(backend: _Backend) -> MessengerApp:
    app = MessengerApp(backend, demo=True, inline_audio_output="null")
    app.AUTO_REFRESH_SECONDS = 60.0
    return app


async def _until(pilot, predicate, timeout: float = 15.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause(0.04)
            await asyncio.sleep(0.01)


async def _open(app: MessengerApp, pilot, thread: str = "t1") -> None:
    await pilot.pause(0.1)
    await app._open_conversation(thread)
    await _until(pilot, lambda: app._conversation_state.rendered_thread_id == thread)


def _plain(static: Static) -> str:
    content = static.content
    return getattr(content, "plain", None) or str(content)


def _status_text(app: MessengerApp) -> str:
    return _plain(app.query_one("#status", Static))


def _quote_rows(widget: MessageWidget) -> list[Static]:
    return [c for c in widget.children if c.has_class("reply-quote")]


def _dominant_color(image: PILImage.Image) -> tuple[int, int, int]:
    small = image.convert("RGB").resize((1, 1))
    return small.getpixel((0, 0))


def _color_close(a: tuple[int, int, int], b: tuple[int, int, int], tol: int = 30) -> bool:
    return all(abs(x - y) <= tol for x, y in zip(a, b))


def _find_widget(app: MessengerApp, message_id: str) -> MessageWidget | None:
    for key, widget in app._resources._message_widgets.items():
        if key[0] == message_id and not widget._tile_mode:
            return widget
    return None


async def _wait_widget(app: MessengerApp, pilot, message_id: str) -> MessageWidget:
    await _until(pilot, lambda: _find_widget(app, message_id) is not None)
    widget = _find_widget(app, message_id)
    assert widget is not None
    return widget


async def _wait_quote(pilot, widget: MessageWidget) -> Static:
    await _until(
        pilot, lambda: any(c.has_class("reply-quote") for c in widget.children)
    )
    rows = _quote_rows(widget)
    assert rows, "no reply-quote row"
    return rows[0]


async def _wait_strip(pilot, widget: MessageWidget):
    await _until(pilot, lambda: widget._reply_thumb_strip is not None)
    strip = widget._reply_thumb_strip
    assert strip is not None
    return strip


async def _wait_strip_image(pilot, widget: MessageWidget, timeout: float = 15.0) -> None:
    strip = await _wait_strip(pilot, widget)
    await _until(
        pilot,
        lambda: any(s._image is not None for s in strip.slots),
        timeout=timeout,
    )


async def _settle(pilot, app: MessengerApp) -> None:
    await _until(
        pilot,
        lambda: not app._downloads.media_queue
        and not app._downloads.media_loading
        and not app._media_state.media_image_loading
        and not app._thumbnails.reply_thumb_loading,
    )
    await pilot.pause(0.2)


# ----------------------------------------------------------------------
# 1. Reply to a photo / video / GIF: one picture, correct colour, no playback
# ----------------------------------------------------------------------


async def test_reply_to_photo_shows_thumbnail_with_target_colour(tmp_path) -> None:
    target_path = _png(tmp_path / "target.png", (64, 48), (200, 30, 30))
    target = _photo("m-target", "a-target", target_path)
    reply = _text_msg(
        "m-reply", "nice shot",
        reply_to=ReplyTo(sender="Ann", text="Shared an image: target.png", id="m-target"),
    )
    backend = _Backend({"t1": [target, reply]}, {("t1", "a-target"): target_path})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        strip = await _wait_strip(pilot, widget)
        assert len(strip.slots) == 1
        await _wait_strip_image(pilot, widget)
        img = strip.slots[0]._image
        assert img is not None
        assert _color_close(_dominant_color(img), (200, 30, 30)), (
            f"thumbnail colour {_dominant_color(img)} != target (200, 30, 30)"
        )
        assert app._inline_player is None or app._inline_player.stopped


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
async def test_reply_to_video_shows_poster_thumbnail(tmp_path) -> None:
    video_path = _mp4(tmp_path / "clip.mp4", "320x240", "blue")
    target = _photo(
        "m-video", "a-video", video_path, kind="video", text="Shared a video: clip.mp4"
    )
    reply = _text_msg(
        "m-reply", "cool video",
        reply_to=ReplyTo(sender="Ann", text="Shared a video: clip.mp4", id="m-video"),
    )
    backend = _Backend({"t1": [target, reply]}, {("t1", "a-video"): video_path})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        strip = await _wait_strip(pilot, widget)
        assert len(strip.slots) == 1
        assert strip.slots[0]._error_text == "Video"
        await _wait_strip_image(pilot, widget)
        assert strip.slots[0]._image is not None
        assert app._inline_player is None or app._inline_player.stopped


async def test_reply_to_gif_shows_poster_thumbnail(tmp_path) -> None:
    gif_path = _gif(tmp_path / "anim.gif", (64, 48), (30, 200, 30))
    target = _photo(
        "m-gif", "a-gif", gif_path, kind="video", text="Shared a GIF: anim.gif"
    )
    reply = _text_msg(
        "m-reply", "lol",
        reply_to=ReplyTo(sender="Ann", text="Shared a GIF: anim.gif", id="m-gif"),
    )
    backend = _Backend({"t1": [target, reply]}, {("t1", "a-gif"): gif_path})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        strip = await _wait_strip(pilot, widget)
        assert len(strip.slots) == 1
        await _wait_strip_image(pilot, widget)
        img = strip.slots[0]._image
        assert img is not None
        assert _color_close(_dominant_color(img), (30, 200, 30), tol=60)
        assert app._inline_player is None or app._inline_player.stopped


# ----------------------------------------------------------------------
# 2. No strip for: text, unsent, not-loaded, file, audio, view-once, no id
# ----------------------------------------------------------------------


async def _assert_no_strip(app, pilot, message_id: str) -> MessageWidget:
    widget = await _wait_widget(app, pilot, message_id)
    await _wait_quote(pilot, widget)
    assert len(_quote_rows(widget)) == 1
    assert widget._reply_thumb_strip is None
    assert widget._reply_thumb is None
    return widget


async def test_no_strip_for_text_target(tmp_path) -> None:
    target = _text_msg("m-text", "hello there")
    reply = _text_msg(
        "m-reply", "hi", reply_to=ReplyTo(sender="Ann", text="hello there", id="m-text")
    )
    backend = _Backend({"t1": [target, reply]}, {})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        await _assert_no_strip(app, pilot, "m-reply")


async def test_no_strip_for_unsent_target(tmp_path) -> None:
    path = _png(tmp_path / "p.png")
    target = _photo("m-target", "a1", path, unsent=True)
    reply = _text_msg(
        "m-reply", "hi", reply_to=ReplyTo(sender="Ann", text="x", id="m-target")
    )
    backend = _Backend({"t1": [target, reply]}, {("t1", "a1"): path})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        await _assert_no_strip(app, pilot, "m-reply")


async def test_no_strip_for_not_loaded_target(tmp_path) -> None:
    reply = _text_msg(
        "m-reply", "hi",
        reply_to=ReplyTo(sender="Ann", text="old photo", id="m-gone"),
    )
    backend = _Backend({"t1": [reply]}, {})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        await _assert_no_strip(app, pilot, "m-reply")


async def test_no_strip_for_file_target(tmp_path) -> None:
    f = tmp_path / "doc.pdf"
    f.write_bytes(b"%PDF-1.4 fake")
    target = _photo("m-file", "a-file", f, kind="file", text="Shared a file: doc.pdf")
    reply = _text_msg(
        "m-reply", "thanks",
        reply_to=ReplyTo(sender="Ann", text="Shared a file: doc.pdf", id="m-file"),
    )
    backend = _Backend({"t1": [target, reply]}, {("t1", "a-file"): f})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        await _assert_no_strip(app, pilot, "m-reply")


async def test_no_strip_for_audio_target(tmp_path) -> None:
    a = tmp_path / "voice.mp3"
    a.write_bytes(b"ID3 fake audio")
    target = _photo("m-audio", "a-audio", a, kind="audio", text="Shared a voice message")
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="voice", id="m-audio")
    )
    backend = _Backend({"t1": [target, reply]}, {("t1", "a-audio"): a})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        await _assert_no_strip(app, pilot, "m-reply")


async def test_no_strip_for_view_once_label(tmp_path) -> None:
    path = _png(tmp_path / "p.png")
    target = _photo("m-target", "a1", path, text="[View once] open in Messenger]")
    reply = _text_msg(
        "m-reply", "hi", reply_to=ReplyTo(sender="Ann", text="photo", id="m-target")
    )
    backend = _Backend({"t1": [target, reply]}, {("t1", "a1"): path})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        await _assert_no_strip(app, pilot, "m-reply")


async def test_no_strip_for_a_real_view_once_photo_target(tmp_path) -> None:
    """A view-once photo never leaks a thumbnail into a reply quote.

    The picture sits locally and the target is an otherwise normal photo, so
    only the label or the view-once mark can keep the strip away.
    """
    path = _png(tmp_path / "once.png")
    label = "[View-once photo: open in Messenger]"
    target = Message(
        sender="Ann",
        text=label,
        id="m-target",
        attachment_id="a1",
        attachment_kind="image",
        attachment_size=path.stat().st_size,
        view_once="available",
    )
    reply = _text_msg(
        "m-reply", "hi", reply_to=ReplyTo(sender="Ann", text=label, id="m-target")
    )
    backend = _Backend({"t1": [target, reply]}, {("t1", "a1"): path})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _assert_no_strip(app, pilot, "m-reply")
        rows = await _wait_quote(pilot, widget)
        # The quote names the picture the way the chat row does: "o" opens it
        # here while the helper still holds it.
        assert VIEW_ONCE_PHOTO_PRESS_LABEL in _plain(rows)
        await _settle(pilot, app)
        assert widget._reply_thumb_strip is None

    assert backend.downloads == []


async def test_no_strip_for_an_opened_view_once_photo_target(tmp_path) -> None:
    """The opened label is not a Messenger label, so the mark stops the strip."""
    path = _png(tmp_path / "once.png")
    label = "[View-once photo: opened]"
    assert not is_messenger_label(label)
    target = Message(
        sender="Ann",
        text=label,
        id="m-target",
        attachment_id="a1",
        attachment_kind="image",
        attachment_size=path.stat().st_size,
        view_once="opened",
    )
    reply = _text_msg(
        "m-reply", "hi", reply_to=ReplyTo(sender="Ann", text=label, id="m-target")
    )
    backend = _Backend({"t1": [target, reply]}, {("t1", "a1"): path})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _assert_no_strip(app, pilot, "m-reply")
        rows = await _wait_quote(pilot, widget)
        assert label in _plain(rows)
        await _settle(pilot, app)
        assert widget._reply_thumb_strip is None

    assert backend.downloads == []


async def test_no_strip_for_payload_without_id(tmp_path) -> None:
    path = _png(tmp_path / "p.png")
    target = _photo("m-target", "a1", path)
    reply = _text_msg(
        "m-reply", "hi",
        reply_to=ReplyTo(sender="Ann", text="Shared an image: p.png"),
    )
    backend = _Backend({"t1": [target, reply]}, {("t1", "a1"): path})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        await _assert_no_strip(app, pilot, "m-reply")


# ----------------------------------------------------------------------
# 3. Replies to two different photos show two different pictures
# ----------------------------------------------------------------------


async def test_two_replies_to_different_photos_show_different_pictures(tmp_path) -> None:
    red = _png(tmp_path / "red.png", (64, 48), (220, 20, 20))
    blue = _png(tmp_path / "blue.png", (64, 48), (20, 20, 220))
    t1 = _photo("m-red", "a-red", red)
    t2 = _photo("m-blue", "a-blue", blue)
    r1 = _text_msg("m-r1", "first", reply_to=ReplyTo(sender="Ann", text="x", id="m-red"))
    r2 = _text_msg("m-r2", "second", reply_to=ReplyTo(sender="Ann", text="y", id="m-blue"))
    backend = _Backend(
        {"t1": [t1, r1, t2, r2]},
        {("t1", "a-red"): red, ("t1", "a-blue"): blue},
    )
    app = _app(backend)
    async with app.run_test(size=(100, 40)) as pilot:
        await _open(app, pilot)
        w1 = await _wait_widget(app, pilot, "m-r1")
        w2 = await _wait_widget(app, pilot, "m-r2")
        await _wait_strip_image(pilot, w1)
        await _wait_strip_image(pilot, w2)
        img1 = w1._reply_thumb_strip.slots[0]._image
        img2 = w2._reply_thumb_strip.slots[0]._image
        assert img1 is not None and img2 is not None
        c1 = _dominant_color(img1)
        c2 = _dominant_color(img2)
        assert _color_close(c1, (220, 20, 20)), f"r1 colour {c1}"
        assert _color_close(c2, (20, 20, 220)), f"r2 colour {c2}"
        assert not _color_close(c1, c2), "the two thumbnails must differ"


# ----------------------------------------------------------------------
# 4. Strip and row height identical before and after the picture arrives
# ----------------------------------------------------------------------


async def test_row_height_stable_before_and_after_picture(tmp_path) -> None:
    target_path = _png(tmp_path / "target.png", (64, 48), (200, 30, 30))
    target = _photo("m-target", "a-target", target_path)
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-target")
    )
    below = _text_msg("m-below", "row below")
    backend = _Backend(
        {"t1": [target, reply, below]}, {("t1", "a-target"): target_path}
    )
    backend.download_gate = asyncio.Event()
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        below_widget = await _wait_widget(app, pilot, "m-below")
        strip = await _wait_strip(pilot, widget)
        await pilot.pause(0.2)

        strip_h_before = strip.region.height
        row_h_before = widget.region.height
        below_y_before = below_widget.region.y
        assert strip_h_before > 0
        assert strip.slots[0]._image is None

        backend.download_gate.set()
        await _wait_strip_image(pilot, widget)
        await pilot.pause(0.1)

        assert strip.region.height == strip_h_before
        assert widget.region.height == row_h_before
        assert below_widget.region.y == below_y_before


async def test_row_height_stable_unknown_dimensions_box_10x3(tmp_path) -> None:
    target_path = _png(tmp_path / "target.png", (64, 48), (200, 30, 30))
    target = _photo("m-target", "a-target", target_path, width=0, height=0)
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-target")
    )
    backend = _Backend({"t1": [target, reply]}, {("t1", "a-target"): target_path})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        strip = await _wait_strip(pilot, widget)
        spec = widget._reply_thumb
        assert spec is not None
        assert spec.items[0].box == (10, 3), f"box {spec.items[0].box} != (10, 3)"
        await pilot.pause(0.1)
        h_before = widget.region.height
        await _wait_strip_image(pilot, widget)
        await pilot.pause(0.1)
        assert widget.region.height == h_before


async def test_row_height_stable_for_album_target(tmp_path) -> None:
    p1 = _png(tmp_path / "p1.png", (64, 48), (200, 30, 30))
    p2 = _png(tmp_path / "p2.png", (64, 48), (30, 200, 30))
    t1 = _photo("m-album", "a1", p1)
    t2 = _photo("m-album", "a2", p2)
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-album")
    )
    below = _text_msg("m-below", "row below")
    backend = _Backend(
        {"t1": [t1, t2, reply, below]},
        {("t1", "a1"): p1, ("t1", "a2"): p2},
    )
    backend.download_gate = asyncio.Event()
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        below_widget = await _wait_widget(app, pilot, "m-below")
        strip = await _wait_strip(pilot, widget)
        assert len(strip.slots) == 2
        await pilot.pause(0.2)
        strip_h = strip.region.height
        row_h = widget.region.height
        below_y = below_widget.region.y

        backend.download_gate.set()
        await _until(pilot, lambda: all(s._image is not None for s in strip.slots))
        await pilot.pause(0.1)
        assert strip.region.height == strip_h
        assert widget.region.height == row_h
        assert below_widget.region.y == below_y


# ----------------------------------------------------------------------
# 5. Failed download keeps the box with "Photo" and is not retried in a loop
# ----------------------------------------------------------------------


async def test_failed_download_keeps_label_and_is_not_retried(tmp_path) -> None:
    target_path = _png(tmp_path / "target.png", (64, 48), (200, 30, 30))
    target = _photo("m-target", "a-target", target_path)
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-target")
    )
    backend = _Backend({"t1": [target, reply]}, {("t1", "a-target"): target_path})
    backend.download_error = OSError("network down")
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        strip = await _wait_strip(pilot, widget)
        cache_key = media_cache_key("t1", "a-target")
        await _until(
            pilot,
            lambda: cache_key in app._thumbnails.reply_thumb_failed or cache_key in app._downloads.media_failed,
        )
        downloads_after_fail = len(backend.downloads)
        assert downloads_after_fail >= 1
        assert strip.slots[0]._image is None
        assert strip.slots[0]._error_text == "Photo"
        box = widget._reply_thumb.items[0].box
        assert box[0] > 0 and box[1] > 0
        for _ in range(5):
            app._controllers.viewport._recompute_media_wanted()
            await pilot.pause(0.1)
        assert len(backend.downloads) == downloads_after_fail, (
            f"download retried: {len(backend.downloads)} != {downloads_after_fail}"
        )


# ----------------------------------------------------------------------
# 6. Target larger than the auto-download limit is never downloaded
# ----------------------------------------------------------------------


async def test_oversized_target_never_downloaded(tmp_path) -> None:
    target_path = _png(tmp_path / "big.png", (64, 48), (200, 30, 30))
    target = _photo("m-target", "a-target", target_path)
    target.attachment_size = app_module.MAX_AUTO_DOWNLOAD_BYTES + 1
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-target")
    )
    backend = _Backend({"t1": [target, reply]}, {("t1", "a-target"): target_path})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        strip = await _wait_strip(pilot, widget)
        await _settle(pilot, app)
        await pilot.pause(0.3)
        thumb_downloads = [d for d in backend.downloads if d[1] == "a-target"]
        assert not thumb_downloads, f"oversized target was downloaded: {thumb_downloads}"


# ----------------------------------------------------------------------
# 7. A picture wanted only by a thumbnail is never decoded at row size
# ----------------------------------------------------------------------


async def test_thumbnail_only_picture_not_decoded_at_row_size(tmp_path) -> None:
    target_path = _png(tmp_path / "target.png", (64, 48), (200, 30, 30))
    target = _photo("m-target", "a-target", target_path)
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-target")
    )
    padding = [_text_msg(f"m-pad-{i}", f"pad {i}") for i in range(80)]
    backend = _Backend(
        {"t1": [target] + padding + [reply]},
        {("t1", "a-target"): target_path},
    )
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        await _wait_strip_image(pilot, widget)
        cache_key = media_cache_key("t1", "a-target")
        assert cache_key in app._thumbnails.reply_thumbs
        target_widget = _find_widget(app, "m-target")
        view = app.query_one("#conversation", ConversationView)
        if target_widget is None or not target_widget.region.overlaps(
            view.scrollable_content_region
        ):
            assert cache_key not in app._media_state.media_images
            assert cache_key not in app._media_state.media_poster_images


# ----------------------------------------------------------------------
# 8. Album targets: 2 photos, 5 photos, mixed kinds, separate messages
# ----------------------------------------------------------------------


async def test_album_two_photos_shows_two_pictures_no_more(tmp_path) -> None:
    p1 = _png(tmp_path / "p1.png", (64, 48), (200, 30, 30))
    p2 = _png(tmp_path / "p2.png", (64, 48), (30, 200, 30))
    t1 = _photo("m-album", "a1", p1)
    t2 = _photo("m-album", "a2", p2)
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-album")
    )
    backend = _Backend(
        {"t1": [t1, t2, reply]}, {("t1", "a1"): p1, ("t1", "a2"): p2}
    )
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        strip = await _wait_strip(pilot, widget)
        assert len(strip.slots) == 2
        assert strip._more is None
        spec = widget._reply_thumb
        assert spec is not None and spec.remaining == 0
        quote = _plain(await _wait_quote(pilot, widget))
        assert "2 photos" in quote, f"quote: {quote}"


async def test_album_five_photos_shows_two_plus_more(tmp_path) -> None:
    paths = [
        _png(tmp_path / f"p{i}.png", (64, 48), (i * 40 % 256, 80, 120))
        for i in range(5)
    ]
    targets = [_photo("m-album", f"a{i}", p) for i, p in enumerate(paths)]
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-album")
    )
    backend = _Backend(
        {"t1": targets + [reply]},
        {("t1", f"a{i}"): p for i, p in enumerate(paths)},
    )
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        strip = await _wait_strip(pilot, widget)
        assert len(strip.slots) == 2
        assert strip._more is not None
        content = strip._more.content
        text = content.plain if hasattr(content, "plain") else str(content)
        assert text == "… +3", f"more text: {text}"
        spec = widget._reply_thumb
        assert spec is not None and spec.remaining == 3
        quote = _plain(await _wait_quote(pilot, widget))
        assert "5 photos" in quote, f"quote: {quote}"


async def test_album_mixed_kinds_quote_says_n_attachments(tmp_path) -> None:
    p1 = _png(tmp_path / "p1.png", (64, 48), (200, 30, 30))
    f1 = tmp_path / "doc.pdf"
    f1.write_bytes(b"%PDF fake")
    t1 = _photo("m-album", "a1", p1, kind="image")
    t2 = _photo("m-album", "a2", f1, kind="file", text="Shared a file: doc.pdf")
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-album")
    )
    backend = _Backend(
        {"t1": [t1, t2, reply]}, {("t1", "a1"): p1, ("t1", "a2"): f1}
    )
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        quote = _plain(await _wait_quote(pilot, widget))
        assert "2 attachments" in quote, f"quote: {quote}"
        strip = await _wait_strip(pilot, widget)
        assert len(strip.slots) == 1


async def test_separate_photo_messages_show_only_exact_one(tmp_path) -> None:
    p1 = _png(tmp_path / "p1.png", (64, 48), (200, 30, 30))
    p2 = _png(tmp_path / "p2.png", (64, 48), (30, 200, 30))
    t1 = _photo("m-p1", "a1", p1, timestamp_ms=1000)
    t2 = _photo("m-p2", "a2", p2, timestamp_ms=2000)
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-p1")
    )
    backend = _Backend(
        {"t1": [t1, t2, reply]}, {("t1", "a1"): p1, ("t1", "a2"): p2}
    )
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        strip = await _wait_strip(pilot, widget)
        assert len(strip.slots) == 1
        spec = widget._reply_thumb
        assert spec is not None and spec.remaining == 0
        await _wait_strip_image(pilot, widget)
        img = strip.slots[0]._image
        assert img is not None
        assert _color_close(_dominant_color(img), (200, 30, 30))


# ----------------------------------------------------------------------
# 9. Narrow window drops to one picture and adapts on resize
# ----------------------------------------------------------------------


async def test_narrow_window_drops_to_one_picture_and_adapts(tmp_path) -> None:
    paths = [
        _png(tmp_path / f"p{i}.png", (64, 48), (i * 40 % 256, 80, 120))
        for i in range(5)
    ]
    targets = [_photo("m-album", f"a{i}", p) for i, p in enumerate(paths)]
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-album")
    )
    backend = _Backend(
        {"t1": targets + [reply]},
        {("t1", f"a{i}"): p for i, p in enumerate(paths)},
    )
    app = _app(backend)
    async with app.run_test(size=(40, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        strip = await _wait_strip(pilot, widget)
        spec = widget._reply_thumb
        assert spec is not None
        available = app._media_available_width()
        # At 40 columns the pair (7+7+1=15) may or may not fit depending on
        # padding; verify the spec matches the available width rule.
        if available < 15:
            assert len(strip.slots) == 1, f"slots={len(strip.slots)} avail={available}"
            assert strip._more is not None
            content = strip._more.content
            text = content.plain if hasattr(content, "plain") else str(content)
            assert text == "… +4", f"more: {text}"
            assert spec.remaining == 4
        else:
            assert len(strip.slots) == 2
            assert strip._more is not None
            assert spec.remaining == 3
        # Strip is inside the row.
        assert strip.region.x >= widget.region.x
        assert strip.region.right <= widget.region.right + 1


# ----------------------------------------------------------------------
# 10. Reply which is itself a photo group: strip in group, height stable
# ----------------------------------------------------------------------


async def test_reply_that_is_photo_group_has_strip_in_group(tmp_path) -> None:
    target_path = _png(tmp_path / "target.png", (64, 48), (200, 30, 30))
    target = _photo("m-target", "a-target", target_path)
    rp1 = _png(tmp_path / "rp1.png", (64, 48), (30, 30, 200))
    rp2 = _png(tmp_path / "rp2.png", (64, 48), (200, 200, 30))
    reply_to = ReplyTo(sender="Ann", text="x", id="m-target")
    r1 = _photo("m-reply-album", "ra1", rp1, reply_to=reply_to, text="Shared an image: rp1.png")
    r2 = _photo("m-reply-album", "ra2", rp2, reply_to=reply_to, text="Shared an image: rp2.png")
    backend = _Backend(
        {"t1": [target, r1, r2]},
        {("t1", "a-target"): target_path, ("t1", "ra1"): rp1, ("t1", "ra2"): rp2},
    )
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        await _until(pilot, lambda: bool(app._resources._media_groups))
        group = app._resources._media_groups[0]
        assert group._reply_thumb is not None
        await _until(pilot, lambda: group._reply_thumb_strip is not None)
        strip = group._reply_thumb_strip
        assert strip is not None
        assert strip.parent is group
        await pilot.pause(0.2)
        # The strip's own height must not change when its picture arrives.
        strip_h_before = strip.region.height
        await _until(pilot, lambda: any(s._image is not None for s in strip.slots))
        await pilot.pause(0.1)
        assert strip.region.height == strip_h_before, (
            f"strip height changed: {strip_h_before} -> {strip.region.height}"
        )


# ----------------------------------------------------------------------
# 11. Target loaded later / unsent later: quote and strip update in place
# ----------------------------------------------------------------------


async def test_target_loaded_later_updates_quote_and_strip_in_place(tmp_path) -> None:
    target_path = _png(tmp_path / "target.png", (64, 48), (200, 30, 30))
    reply = _text_msg(
        "m-reply", "nice",
        reply_to=ReplyTo(sender="Ann", text="old preview", id="m-target"),
    )
    backend = _Backend({"t1": [reply]}, {})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        await _wait_quote(pilot, widget)
        widget_obj = widget
        assert widget._reply_thumb_strip is None
        quote_before = _plain(_quote_rows(widget)[0])

        # Simulate older history arriving: the target message appears.
        target = _photo("m-target", "a-target", target_path)
        backend.message_data["t1"] = [target, reply]
        backend.attachments[("t1", "a-target")] = target_path
        app._current_messages = [target, reply]
        app._controllers.reply_thumbnails._index_reply_targets(app._current_messages)
        app._controllers.messages._refresh_message_render(force=True)
        await _until(pilot, lambda: widget._reply_thumb_strip is not None)

        assert _find_widget(app, "m-reply") is widget_obj
        quote_after = _plain(_quote_rows(widget)[0])
        assert quote_after != quote_before, (
            f"quote did not update: {quote_before!r} == {quote_after!r}"
        )
        assert widget._reply_thumb_strip is not None


async def test_target_unsent_later_updates_in_place(tmp_path) -> None:
    target_path = _png(tmp_path / "target.png", (64, 48), (200, 30, 30))
    target = _photo("m-target", "a-target", target_path)
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-target")
    )
    backend = _Backend({"t1": [target, reply]}, {("t1", "a-target"): target_path})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        await _wait_strip_image(pilot, widget)
        widget_obj = widget

        # Simulate the target being unsent.
        target.unsent = True
        target.attachment_id = ""
        target.attachment_kind = ""
        app._current_messages = [target, reply]
        app._controllers.reply_thumbnails._index_reply_targets(app._current_messages)
        app._controllers.messages._refresh_message_render(force=True)
        await _until(pilot, lambda: widget._reply_thumb_strip is None)

        assert _find_widget(app, "m-reply") is widget_obj
        assert widget._reply_thumb_strip is None
        quote = _plain(_quote_rows(widget)[0])
        assert "unsent" in quote.lower(), f"quote: {quote}"


# ----------------------------------------------------------------------
# 12. Link target: quote uses full text when loaded
# ----------------------------------------------------------------------


async def test_link_target_quote_uses_full_text_when_loaded(tmp_path) -> None:
    target = _text_msg("m-link", "Check this out\nhttps://example.com/some/page")
    reply = _text_msg(
        "m-reply", "interesting",
        reply_to=ReplyTo(sender="Ann", text="Check this out\nhttps://example.com/some/page", id="m-link"),
    )
    target2 = _text_msg("m-link2", "https://example.com/other")
    reply2 = _text_msg(
        "m-reply2", "also",
        reply_to=ReplyTo(sender="Ann", text="https://example.com/other", id="m-link2"),
    )
    backend = _Backend({"t1": [target, reply, target2, reply2]}, {})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        w1 = await _wait_widget(app, pilot, "m-reply")
        w2 = await _wait_widget(app, pilot, "m-reply2")
        q1 = _plain(await _wait_quote(pilot, w1))
        q2 = _plain(await _wait_quote(pilot, w2))
        assert "Check this out" in q1, f"q1: {q1}"
        assert "example.com" in q1, f"q1: {q1}"
        assert "example.com" in q2, f"q2: {q2}"
        assert w1._reply_thumb_strip is None
        assert w2._reply_thumb_strip is None


# ----------------------------------------------------------------------
# 13. Compose bar text after pressing r on an album and a link message
# ----------------------------------------------------------------------


async def test_compose_bar_after_r_on_album(tmp_path) -> None:
    p1 = _png(tmp_path / "p1.png", (64, 48), (200, 30, 30))
    p2 = _png(tmp_path / "p2.png", (64, 48), (30, 200, 30))
    t1 = _photo("m-album", "a1", p1)
    t2 = _photo("m-album", "a2", p2)
    backend = _Backend({"t1": [t1, t2]}, {("t1", "a1"): p1, ("t1", "a2"): p2})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        # Album messages render as tiles inside a MediaGroup; wait for the group.
        await _until(pilot, lambda: bool(app._resources._media_groups))
        app._selection_state.message_cursor_thread_id = "t1"
        app._selection_state.message_cursor_id = "m-album"
        app._selection_state.album_cursor["m-album"] = 0
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await pilot.pause(0.2)
        await pilot.press("r")
        await _until(pilot, lambda: app._composer_state.reply_target is not None)
        bar = app.query_one("#reply-bar", Static)
        assert bar.has_class("visible")
        text = _plain(bar)
        assert text.startswith("Replying to Ann:"), f"bar: {text}"
        assert "2 photos" in text, f"bar: {text}"


async def test_compose_bar_after_r_on_link_message(tmp_path) -> None:
    target = _text_msg("m-link", "Check this\nhttps://example.com/page")
    backend = _Backend({"t1": [target]}, {})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        await _wait_widget(app, pilot, "m-link")
        app._selection_state.message_cursor_thread_id = "t1"
        app._selection_state.message_cursor_id = "m-link"
        app.query_one("#conversation", ConversationView).focus()
        await pilot.pause(0.1)
        await pilot.press("r")
        await pilot.pause(0.2)
        bar = app.query_one("#reply-bar", Static)
        assert bar.has_class("visible")
        text = _plain(bar)
        assert text.startswith("Replying to Ann:"), f"bar: {text}"
        assert "example.com" in text, f"bar: {text}"


# ----------------------------------------------------------------------
# 14. Jumping: click quote / pictures / more, key g, status messages
# ----------------------------------------------------------------------


async def test_jump_click_on_quote_text(tmp_path) -> None:
    target_path = _png(tmp_path / "target.png", (64, 48), (200, 30, 30))
    target = _photo("m-target", "a-target", target_path)
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-target")
    )
    backend = _Backend({"t1": [target, reply]}, {("t1", "a-target"): target_path})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        quote = await _wait_quote(pilot, widget)
        await pilot.click(quote, offset=(2, 0))
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "m-target", f"cursor: {app._selection_state.message_cursor_id}"


async def test_jump_click_on_picture_selects_album_index(tmp_path) -> None:
    """Clicking picture 2 of a 2-photo album strip selects album index 1."""
    p1 = _png(tmp_path / "p1.png", (64, 48), (200, 30, 30))
    p2 = _png(tmp_path / "p2.png", (64, 48), (30, 200, 30))
    t1 = _photo("m-album", "a1", p1)
    t2 = _photo("m-album", "a2", p2)
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-album")
    )
    backend = _Backend(
        {"t1": [t1, t2, reply]}, {("t1", "a1"): p1, ("t1", "a2"): p2}
    )
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        strip = await _wait_strip(pilot, widget)
        assert len(strip.slots) == 2
        await pilot.pause(0.1)

        # Click picture 2 (index 1) directly, without a prior jump.
        await pilot.click(strip.slots[1], offset=(1, 1))
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "m-album"
        assert app._selection_state.album_cursor.get("m-album") == 1, (
            f"album cursor: {app._selection_state.album_cursor.get('m-album')}"
        )


async def test_jump_click_on_first_picture_selects_index_zero(tmp_path) -> None:
    """Clicking picture 1 of a 2-photo album strip selects album index 0."""
    p1 = _png(tmp_path / "p1.png", (64, 48), (200, 30, 30))
    p2 = _png(tmp_path / "p2.png", (64, 48), (30, 200, 30))
    t1 = _photo("m-album", "a1", p1)
    t2 = _photo("m-album", "a2", p2)
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-album")
    )
    backend = _Backend(
        {"t1": [t1, t2, reply]}, {("t1", "a1"): p1, ("t1", "a2"): p2}
    )
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        strip = await _wait_strip(pilot, widget)
        assert len(strip.slots) == 2
        await pilot.pause(0.1)
        await pilot.click(strip.slots[0], offset=(1, 1))
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "m-album"
        assert app._selection_state.album_cursor.get("m-album") == 0


async def test_jump_click_on_more_label_selects_index_zero(tmp_path) -> None:
    paths = [
        _png(tmp_path / f"p{i}.png", (64, 48), (i * 40 % 256, 80, 120))
        for i in range(5)
    ]
    targets = [_photo("m-album", f"a{i}", p) for i, p in enumerate(paths)]
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-album")
    )
    backend = _Backend(
        {"t1": targets + [reply]},
        {("t1", f"a{i}"): p for i, p in enumerate(paths)},
    )
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        strip = await _wait_strip(pilot, widget)
        assert strip._more is not None
        await pilot.pause(0.1)
        await pilot.click(strip._more, offset=(1, 0))
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "m-album"
        assert app._selection_state.album_cursor.get("m-album") == 0


async def test_jump_key_g(tmp_path) -> None:
    target_path = _png(tmp_path / "target.png", (64, 48), (200, 30, 30))
    target = _photo("m-target", "a-target", target_path)
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-target")
    )
    backend = _Backend({"t1": [target, reply]}, {("t1", "a-target"): target_path})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        await _wait_widget(app, pilot, "m-reply")
        app._selection_state.message_cursor_thread_id = "t1"
        app._selection_state.message_cursor_id = "m-reply"
        app.query_one("#conversation", ConversationView).focus()
        await pilot.pause(0.1)
        await pilot.press("g")
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "m-target", f"cursor after g: {app._selection_state.message_cursor_id}"


async def test_jump_status_not_loaded_word_for_word(tmp_path) -> None:
    reply = _text_msg(
        "m-reply", "nice",
        reply_to=ReplyTo(sender="Ann", text="x", id="m-gone"),
    )
    backend = _Backend({"t1": [reply]}, {})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        quote = await _wait_quote(pilot, widget)
        await pilot.click(quote, offset=(2, 0))
        await pilot.pause(0.2)
        status = _status_text(app)
        assert status == "The original message is further back. Scroll up to load older messages.", f"status: {status!r}"


async def test_jump_status_unsent_word_for_word(tmp_path) -> None:
    target_path = _png(tmp_path / "target.png", (64, 48), (200, 30, 30))
    target = _photo("m-target", "a-target", target_path, unsent=True)
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-target")
    )
    backend = _Backend({"t1": [target, reply]}, {("t1", "a-target"): target_path})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        quote = await _wait_quote(pilot, widget)
        await pilot.click(quote, offset=(2, 0))
        await pilot.pause(0.2)
        status = _status_text(app)
        assert status == "The original message was unsent.", f"status: {status!r}"


async def test_jump_status_no_id_word_for_word(tmp_path) -> None:
    """A reply whose payload has no id: 'g' shows the 'not known' status.

    Clicking the quote does not trigger a jump here because _reply_hit
    returns None when reply_to.id is empty (SPEC: click target 'reply'
    requires an id).  The 'g' key path calls _jump_to_reply_target
    unconditionally for any reply_to.
    """
    reply = _text_msg(
        "m-reply", "nice",
        reply_to=ReplyTo(sender="Ann", text="some old text"),
    )
    backend = _Backend({"t1": [reply]}, {})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        await _wait_widget(app, pilot, "m-reply")
        app._selection_state.message_cursor_thread_id = "t1"
        app._selection_state.message_cursor_id = "m-reply"
        app.query_one("#conversation", ConversationView).focus()
        await pilot.pause(0.1)
        await pilot.press("g")
        await pilot.pause(0.2)
        status = _status_text(app)
        assert status == "The original message is not known for this reply.", f"status: {status!r}"


async def test_jump_does_not_start_history_load(tmp_path) -> None:
    target_path = _png(tmp_path / "target.png", (64, 48), (200, 30, 30))
    target = _photo("m-target", "a-target", target_path)
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-target")
    )
    backend = _Backend({"t1": [target, reply]}, {("t1", "a-target"): target_path})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        quote = await _wait_quote(pilot, widget)
        await pilot.click(quote, offset=(2, 0))
        await pilot.pause(0.3)
        assert not backend.history_calls, f"history loaded: {backend.history_calls}"


async def test_double_click_on_quote_does_not_open_or_enlarge(tmp_path) -> None:
    target_path = _png(tmp_path / "target.png", (64, 48), (200, 30, 30))
    target = _photo("m-target", "a-target", target_path)
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-target")
    )
    backend = _Backend({"t1": [target, reply]}, {("t1", "a-target"): target_path})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        quote = await _wait_quote(pilot, widget)
        h_before = widget.region.height
        await pilot.click(quote, offset=(2, 0), times=2)
        await pilot.pause(0.3)
        from m_tui.media_viewer import MediaViewer

        assert not isinstance(app.screen, MediaViewer)
        assert widget.region.height == h_before


async def test_jump_target_outside_mounted_window(tmp_path) -> None:
    target_path = _png(tmp_path / "target.png", (64, 48), (200, 30, 30))
    target = _photo("m-target", "a-target", target_path)
    padding = [_text_msg(f"m-pad-{i}", f"pad {i}") for i in range(200)]
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-target")
    )
    backend = _Backend(
        {"t1": [target] + padding + [reply]}, {("t1", "a-target"): target_path}
    )
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        quote = await _wait_quote(pilot, widget)
        await pilot.click(quote, offset=(2, 0))
        await pilot.pause(0.5)
        assert app._selection_state.message_cursor_id == "m-target", f"cursor: {app._selection_state.message_cursor_id}"


async def test_jump_works_for_text_target(tmp_path) -> None:
    t_text = _text_msg("m-text", "hello world")
    r_text = _text_msg(
        "m-r-text", "hi", reply_to=ReplyTo(sender="Ann", text="hello world", id="m-text")
    )
    backend = _Backend({"t1": [t_text, r_text]}, {})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        w = await _wait_widget(app, pilot, "m-r-text")
        quote = await _wait_quote(pilot, w)
        await pilot.pause(0.1)
        await pilot.click(quote, offset=(2, 0))
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "m-text", f"cursor: {app._selection_state.message_cursor_id}"


async def test_jump_works_for_file_target(tmp_path) -> None:
    f = tmp_path / "doc.pdf"
    f.write_bytes(b"%PDF fake")
    t_file = _photo("m-file", "a-file", f, kind="file", text="Shared a file: doc.pdf")
    r_file = _text_msg(
        "m-r-file", "thanks",
        reply_to=ReplyTo(sender="Ann", text="Shared a file: doc.pdf", id="m-file"),
    )
    backend = _Backend({"t1": [t_file, r_file]}, {("t1", "a-file"): f})
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        w2 = await _wait_widget(app, pilot, "m-r-file")
        quote2 = await _wait_quote(pilot, w2)
        await pilot.pause(0.1)
        await pilot.click(quote2, offset=(2, 0))
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "m-file", f"cursor: {app._selection_state.message_cursor_id}"


# ----------------------------------------------------------------------
# 15. Culling
# ----------------------------------------------------------------------


async def test_culling_scrolled_away_slot_has_no_image(tmp_path) -> None:
    target_path = _png(tmp_path / "target.png", (64, 48), (200, 30, 30))
    target = _photo("m-target", "a-target", target_path)
    padding = [_text_msg(f"m-pad-{i}", f"pad {i}") for i in range(100)]
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-target")
    )
    backend = _Backend(
        {"t1": [target] + padding + [reply]}, {("t1", "a-target"): target_path}
    )
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        strip = await _wait_strip(pilot, widget)
        # Wait for the image, then trigger a cull pass to push it to the slot.
        cache_key = media_cache_key("t1", "a-target")
        await _until(pilot, lambda: cache_key in app._thumbnails.reply_thumbs)
        app._controllers.viewport._recompute_media_wanted()
        await pilot.pause(0.2)
        assert strip.slots[0]._image is not None

        # Scroll far away from the reply.
        view = app.query_one("#conversation", ConversationView)
        view.release_anchor()
        view.scroll_to(y=0, animate=False)
        await pilot.pause(0.3)
        app._controllers.viewport._recompute_media_wanted()
        await pilot.pause(0.3)

        if not widget.region.overlaps(view.scrollable_content_region):
            assert strip.slots[0]._image is None, "off-screen slot still holds image"


async def test_two_replies_same_photo_only_visible_has_image(tmp_path) -> None:
    target_path = _png(tmp_path / "target.png", (64, 48), (200, 30, 30))
    target = _photo("m-target", "a-target", target_path)
    r1 = _text_msg(
        "m-r1", "first", reply_to=ReplyTo(sender="Ann", text="x", id="m-target")
    )
    padding = [_text_msg(f"m-pad-{i}", f"pad {i}") for i in range(60)]
    r2 = _text_msg(
        "m-r2", "second", reply_to=ReplyTo(sender="Ann", text="x", id="m-target")
    )
    backend = _Backend(
        {"t1": [target, r1] + padding + [r2]}, {("t1", "a-target"): target_path}
    )
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        w1 = await _wait_widget(app, pilot, "m-r1")
        w2 = await _wait_widget(app, pilot, "m-r2")
        s1 = await _wait_strip(pilot, w1)
        s2 = await _wait_strip(pilot, w2)
        view = app.query_one("#conversation", ConversationView)
        viewport = view.scrollable_content_region

        vis1 = w1.region.overlaps(viewport)
        vis2 = w2.region.overlaps(viewport)
        # A finished picture must reach a visible slot by itself: wait for
        # the decode and for the image to land on the visible host's slot.
        cache_key = media_cache_key("t1", "a-target")
        await _until(pilot, lambda: cache_key in app._thumbnails.reply_thumbs)
        if vis1 and not vis2:
            await _until(pilot, lambda: s1.slots[0]._image is not None)
            await pilot.pause(0.1)
            assert s2.slots[0]._image is None
        elif vis2 and not vis1:
            await _until(pilot, lambda: s2.slots[0]._image is not None)
            await pilot.pause(0.1)
            assert s1.slots[0]._image is None


async def test_reply_thumbs_lru_stays_within_max(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(app_module.MessengerApp, "_MAX_REPLY_THUMBS", 3)
    paths = [
        _png(tmp_path / f"p{i}.png", (64, 48), (i * 50 % 256, 80, 120))
        for i in range(8)
    ]
    messages: list[Message] = []
    attachments: dict[tuple[str, str], Path] = {}
    for i, p in enumerate(paths):
        t = _photo(f"m-t{i}", f"a{i}", p)
        r = _text_msg(
            f"m-r{i}", f"reply {i}",
            reply_to=ReplyTo(sender="Ann", text="x", id=f"m-t{i}"),
        )
        messages.extend([t, r])
        attachments[("t1", f"a{i}")] = p
    backend = _Backend({"t1": messages}, attachments)
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        await _settle(pilot, app)
        await pilot.pause(0.5)
        assert len(app._thumbnails.reply_thumbs) <= 3, (
            f"_reply_thumbs has {len(app._thumbnails.reply_thumbs)} entries, max 3"
        )


async def test_chat_switch_clears_reply_thumb_state(tmp_path) -> None:
    p1 = _png(tmp_path / "p1.png", (64, 48), (200, 30, 30))
    t1 = _photo("m-t1", "a1", p1)
    r1 = _text_msg(
        "m-r1", "hi", reply_to=ReplyTo(sender="Ann", text="x", id="m-t1")
    )
    # t2 has only plain text messages: no reply thumbnails at all.
    t2_messages = [_text_msg(f"m-t2-{i}", f"plain {i}") for i in range(3)]
    backend = _Backend(
        {"t1": [t1, r1], "t2": t2_messages},
        {("t1", "a1"): p1},
    )
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot, "t1")
        await _settle(pilot, app)
        assert app._thumbnails.reply_thumbs or app._thumbnails.reply_thumb_active or app._thumbnails.reply_thumb_boxes
        await _open(app, pilot, "t2")
        await pilot.pause(0.3)
        assert not app._thumbnails.reply_thumbs, f"thumbs: {app._thumbnails.reply_thumbs}"
        assert not app._thumbnails.reply_thumb_active, f"active: {app._thumbnails.reply_thumb_active}"
        assert not app._thumbnails.reply_thumb_failed, f"failed: {app._thumbnails.reply_thumb_failed}"
        assert not app._thumbnails.reply_thumb_loading, f"loading: {app._thumbnails.reply_thumb_loading}"
        assert not app._thumbnails.reply_thumb_boxes, f"boxes: {app._thumbnails.reply_thumb_boxes}"


# ----------------------------------------------------------------------
# 16. Mixed-kind albums: album index counts every attachment, not just pictures
# ----------------------------------------------------------------------


async def test_album_file_plus_two_photos_mixed_kinds(tmp_path) -> None:
    """file+photo+photo under one id: pictures at album index 1 and 2.

    The file is album part 0, so the two photos are parts 1 and 2.  The
    strip shows both pictures, "… +1" (3 attachments - 2 shown), and the
    quote says "3 attachments".  Clicking the first picture selects
    album index 1.
    """
    f1 = tmp_path / "doc.pdf"
    f1.write_bytes(b"%PDF fake")
    p1 = _png(tmp_path / "p1.png", (64, 48), (200, 30, 30))
    p2 = _png(tmp_path / "p2.png", (64, 48), (30, 200, 30))
    t_file = _photo("m-album", "a-file", f1, kind="file", text="Shared a file: doc.pdf")
    t_p1 = _photo("m-album", "a-p1", p1)
    t_p2 = _photo("m-album", "a-p2", p2)
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-album")
    )
    backend = _Backend(
        {"t1": [t_file, t_p1, t_p2, reply]},
        {("t1", "a-file"): f1, ("t1", "a-p1"): p1, ("t1", "a-p2"): p2},
    )
    app = _app(backend)
    async with app.run_test(size=(100, 40)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        strip = await _wait_strip(pilot, widget)
        spec = widget._reply_thumb
        assert spec is not None
        assert len(strip.slots) == 2, f"slots={len(strip.slots)}"
        # Album index is the position among ALL parts, not among pictures.
        assert spec.items[0].album_index == 1, (
            f"item0 album_index={spec.items[0].album_index}, expected 1"
        )
        assert spec.items[1].album_index == 2, (
            f"item1 album_index={spec.items[1].album_index}, expected 2"
        )
        # remaining counts every attachment: 3 - 2 shown = 1.
        assert spec.remaining == 1, f"remaining={spec.remaining}"
        assert strip._more is not None
        assert _plain(strip._more) == "… +1", f"more: {_plain(strip._more)!r}"
        quote = _plain(await _wait_quote(pilot, widget))
        assert "3 attachments" in quote, f"quote: {quote!r}"
        # Clicking the first picture jumps to album index 1.
        await pilot.pause(0.1)
        await pilot.click(strip.slots[0], offset=(1, 1))
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "m-album"
        assert app._selection_state.album_cursor.get("m-album") == 1, (
            f"album cursor: {app._selection_state.album_cursor.get('m-album')}"
        )


async def test_album_photo_plus_file_one_picture_plus_one(tmp_path) -> None:
    """photo+file under one id: one picture and "… +1".

    Only the photo is a picture candidate, but the file still counts in
    the remaining total: 2 attachments - 1 shown = 1.
    """
    p1 = _png(tmp_path / "p1.png", (64, 48), (200, 30, 30))
    f1 = tmp_path / "doc.pdf"
    f1.write_bytes(b"%PDF fake")
    t_p1 = _photo("m-album", "a-p1", p1)
    t_file = _photo("m-album", "a-file", f1, kind="file", text="Shared a file: doc.pdf")
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-album")
    )
    backend = _Backend(
        {"t1": [t_p1, t_file, reply]},
        {("t1", "a-p1"): p1, ("t1", "a-file"): f1},
    )
    app = _app(backend)
    async with app.run_test(size=(100, 40)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        strip = await _wait_strip(pilot, widget)
        spec = widget._reply_thumb
        assert spec is not None
        assert len(strip.slots) == 1, f"slots={len(strip.slots)}"
        assert spec.items[0].album_index == 0
        assert spec.remaining == 1, f"remaining={spec.remaining}"
        assert strip._more is not None
        assert _plain(strip._more) == "… +1", f"more: {_plain(strip._more)!r}"


# ----------------------------------------------------------------------
# 17. Resize: narrow drops the second picture, widen brings it back
# ----------------------------------------------------------------------


async def test_resize_narrow_drops_to_one_picture_and_widen_restores(
    tmp_path, monkeypatch
) -> None:
    """5-photo album: 2 pictures at 100 cols, 1 when narrow, 2 when wide again.

    The width check must include the "… +N" text, not just the picture
    boxes: the strip is dropped when the full spec width exceeds the
    available width.
    """
    paths = [
        _png(tmp_path / f"p{i}.png", (64, 48), (i * 40 % 256, 80, 120))
        for i in range(5)
    ]
    targets = [_photo("m-album", f"a{i}", p) for i, p in enumerate(paths)]
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-album")
    )
    backend = _Backend(
        {"t1": targets + [reply]},
        {("t1", f"a{i}"): p for i, p in enumerate(paths)},
    )
    app = _app(backend)
    async with app.run_test(size=(100, 40)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        strip = await _wait_strip(pilot, widget)
        spec = widget._reply_thumb
        assert spec is not None
        assert len(strip.slots) == 2, f"slots={len(strip.slots)}"
        assert spec.remaining == 3
        assert strip._more is not None
        assert _plain(strip._more) == "… +3"
        # Full strip width: both picture boxes + gaps + the "… +3" text.
        pair_width = spec.width

        # Narrow until the pair + text no longer fits.  The chat list hides
        # below 76 columns; measure _media_available_width, don't guess.
        narrowed = False
        for w in (60, 50, 40, 36, 32, 30, 28, 26, 24, 22, 20, 18):
            await pilot.resize_terminal(w, 40)
            await pilot.pause(0.25)
            if app._media_available_width() < pair_width:
                narrowed = True
                break
        if not narrowed:
            # No legal window size is narrow enough: lower the reported
            # width and trigger a recompute, as the brief allows.
            monkeypatch.setattr(
                app, "_media_available_width", lambda: pair_width - 1
            )
            app._controllers.viewport._recompute_media_wanted()
            await pilot.pause(0.2)

        # The strip must drop to one picture with "… +4".
        await _until(
            pilot, lambda: len(widget._reply_thumb_strip.slots) == 1, timeout=5
        )
        strip = widget._reply_thumb_strip
        spec = widget._reply_thumb
        assert spec is not None
        assert spec.remaining == 4, f"remaining={spec.remaining}"
        assert strip._more is not None
        assert _plain(strip._more) == "… +4", f"more: {_plain(strip._more)!r}"

        # Widen again: the second picture comes back.
        await pilot.resize_terminal(100, 40)
        await _until(
            pilot, lambda: len(widget._reply_thumb_strip.slots) == 2, timeout=5
        )
        spec = widget._reply_thumb
        assert spec is not None
        assert spec.remaining == 3
        strip = widget._reply_thumb_strip
        assert strip._more is not None
        assert _plain(strip._more) == "… +3"


# ----------------------------------------------------------------------
# 18. A reply that is itself a playing video keeps its inline player
# ----------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
async def test_inline_player_survives_target_unsend_and_reload(tmp_path) -> None:
    """A video reply with an active inline player keeps it across target changes.

    The target is unsent (quote and strip change), then loaded back (quote
    and strip change again).  The inline widget object must be the same and
    not stopped throughout: a playing inline video is never recomposed.
    """
    target_path = _png(tmp_path / "target.png", (64, 48), (200, 30, 30))
    video_path = _mp4(tmp_path / "reply.mp4", "320x240", "blue")
    target = _photo("m-target", "a-target", target_path)
    reply = _photo(
        "m-reply", "a-reply", video_path, kind="video",
        text="Shared a video: reply.mp4",
        reply_to=ReplyTo(sender="Ann", text="x", id="m-target"),
    )
    backend = _Backend(
        {"t1": [target, reply]},
        {("t1", "a-target"): target_path, ("t1", "a-reply"): video_path},
    )
    app = _app(backend)
    async with app.run_test(size=(100, 40)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        # Wait for the video poster, then start inline playback.
        cache_key = media_cache_key("t1", "a-reply")
        await _until(pilot, lambda: cache_key in app._media_state.media_ready, timeout=15)
        app._selection_state.message_cursor_thread_id = "t1"
        app._selection_state.message_cursor_id = "m-reply"
        app.query_one("#conversation", ConversationView).focus()
        await pilot.pause(0.1)
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None, timeout=15)
        player = app._inline_player
        inline_widget = widget._inline_widget
        assert inline_widget is not None
        await _until(pilot, lambda: player.widget.frames_displayed >= 1, timeout=10)

        strip = await _wait_strip(pilot, widget)
        quote_before = _plain(_quote_rows(widget)[0])

        # Unsend the target: quote and strip change, player survives.
        target.unsent = True
        target.attachment_id = ""
        target.attachment_kind = ""
        app._current_messages = [target, reply]
        app._controllers.reply_thumbnails._index_reply_targets(app._current_messages)
        app._controllers.messages._refresh_message_render(force=True)
        await _until(pilot, lambda: widget._reply_thumb_strip is None, timeout=5)
        assert app._inline_player is player, "inline player was replaced"
        assert not player.stopped, "inline player was stopped"
        assert widget._inline_widget is inline_widget, "inline widget changed"
        quote_unsent = _plain(_quote_rows(widget)[0])
        assert quote_unsent != quote_before, "quote did not change on unsend"
        assert "unsent" in quote_unsent.lower(), f"quote: {quote_unsent!r}"

        # Load the target back: quote and strip change again, player survives.
        target.unsent = False
        target.attachment_id = "a-target"
        target.attachment_kind = "image"
        app._current_messages = [target, reply]
        app._controllers.reply_thumbnails._index_reply_targets(app._current_messages)
        app._controllers.messages._refresh_message_render(force=True)
        await _until(pilot, lambda: widget._reply_thumb_strip is not None, timeout=5)
        assert app._inline_player is player, "inline player was replaced"
        assert not player.stopped, "inline player was stopped"
        assert widget._inline_widget is inline_widget, "inline widget changed"
        quote_reloaded = _plain(_quote_rows(widget)[0])
        assert quote_reloaded != quote_unsent, "quote did not change on reload"


# ----------------------------------------------------------------------
# 19. MediaGroup reply: real pilot clicks on quote, picture, and tile
# ----------------------------------------------------------------------


async def test_media_group_reply_quote_and_strip_clicks(tmp_path) -> None:
    """Clicks on a MediaGroup reply: quote and pictures jump, tiles select.

    The reply is a group of 2 photos under one id which replies to a
    2-photo album.  Clicking the quote text selects the original at album
    index 0; clicking the second picture selects album index 1; clicking a
    tile still selects the tile's own message.
    """
    tp1 = _png(tmp_path / "tp1.png", (64, 48), (200, 30, 30))
    tp2 = _png(tmp_path / "tp2.png", (64, 48), (30, 200, 30))
    t1 = _photo("m-album", "ta1", tp1)
    t2 = _photo("m-album", "ta2", tp2)
    rp1 = _png(tmp_path / "rp1.png", (64, 48), (30, 30, 200))
    rp2 = _png(tmp_path / "rp2.png", (64, 48), (200, 200, 30))
    reply_to = ReplyTo(sender="Ann", text="x", id="m-album")
    r1 = _photo("m-reply-group", "ra1", rp1, reply_to=reply_to)
    r2 = _photo("m-reply-group", "ra2", rp2, reply_to=reply_to)
    backend = _Backend(
        {"t1": [t1, t2, r1, r2]},
        {
            ("t1", "ta1"): tp1, ("t1", "ta2"): tp2,
            ("t1", "ra1"): rp1, ("t1", "ra2"): rp2,
        },
    )
    app = _app(backend)
    async with app.run_test(size=(100, 60)) as pilot:
        await _open(app, pilot)
        await _until(pilot, lambda: len(app._resources._media_groups) >= 2)
        # Find the reply group (its first tile has a reply_to), not the
        # target album group.
        group = next(
            g
            for g in app._resources._media_groups
            if g.tile_keys
            and g.tiles[g.tile_keys[0]].message.reply_to is not None
        )
        assert group._reply_thumb is not None
        await _until(pilot, lambda: group._reply_thumb_strip is not None)
        strip = group._reply_thumb_strip
        assert strip is not None
        await _until(pilot, lambda: len(strip.slots) == 2)
        # Scroll the group into view so pilot clicks land on screen.
        view = app.query_one("#conversation", ConversationView)
        view.release_anchor()
        view.scroll_to(y=max(0, app._view_region(group).y - 2), animate=False)
        await pilot.pause(0.2)

        # Click the quote text: selects the original at album index 0.
        quote = group._quote
        assert quote.display
        await pilot.pause(0.1)
        await pilot.click(quote, offset=(2, 0))
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "m-album", (
            f"cursor: {app._selection_state.message_cursor_id}"
        )
        assert app._selection_state.album_cursor.get("m-album") == 0

        # Click the second picture: selects the original at album index 1.
        await pilot.click(strip.slots[1], offset=(1, 1))
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "m-album"
        assert app._selection_state.album_cursor.get("m-album") == 1, (
            f"album cursor: {app._selection_state.album_cursor.get('m-album')}"
        )

        # Clicking a tile still selects the tile's own message.
        tile = group.tiles[group.tile_keys[0]]
        await pilot.click(tile, offset=(1, 1))
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "m-reply-group", (
            f"cursor: {app._selection_state.message_cursor_id}"
        )


# ----------------------------------------------------------------------
# 20. Shortcuts line and status hint for "g original"
# ----------------------------------------------------------------------


def _shortcuts_lines(app: MessengerApp) -> list[str]:
    content = app.query_one("#shortcuts", Static).content
    text = content.plain if hasattr(content, "plain") else str(content)
    return text.split("\n")


async def test_shortcuts_g_original_only_for_reply_with_id(tmp_path) -> None:
    """The shortcuts second line shows "g original" only for a reply with id."""
    target_path = _png(tmp_path / "target.png", (64, 48), (200, 30, 30))
    target = _photo("m-target", "a-target", target_path)
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-target")
    )
    plain = _text_msg("m-plain", "hello")
    backend = _Backend(
        {"t1": [target, reply, plain]}, {("t1", "a-target"): target_path}
    )
    app = _app(backend)
    async with app.run_test(size=(100, 40)) as pilot:
        await _open(app, pilot)
        await _wait_widget(app, pilot, "m-reply")
        await _wait_widget(app, pilot, "m-plain")

        # Select the reply: second line has "g original".
        app._selection_state.message_cursor_thread_id = "t1"
        app._selection_state.message_cursor_id = "m-reply"
        app.query_one("#conversation", ConversationView).focus()
        app._update_shortcuts()
        await pilot.pause(0.1)
        lines_reply = _shortcuts_lines(app)
        assert len(lines_reply) >= 2
        assert "g original" in lines_reply[1], f"line2: {lines_reply[1]!r}"
        first_line_reply = lines_reply[0]

        # Select a plain message: no "g original", same first line.
        app._selection_state.message_cursor_id = "m-plain"
        app._update_shortcuts()
        await pilot.pause(0.1)
        lines_plain = _shortcuts_lines(app)
        assert len(lines_plain) >= 2
        assert "g original" not in lines_plain[1], f"line2: {lines_plain[1]!r}"
        assert lines_plain[0] == first_line_reply, (
            f"first line changed: {lines_plain[0]!r} != {first_line_reply!r}"
        )


async def test_status_after_up_contains_g_hint_only_for_reply(tmp_path) -> None:
    """The status after Up shows "g goes to the original" only for a reply."""
    target_path = _png(tmp_path / "target.png", (64, 48), (200, 30, 30))
    target = _photo("m-target", "a-target", target_path)
    reply = _text_msg(
        "m-reply", "nice", reply_to=ReplyTo(sender="Ann", text="x", id="m-target")
    )
    plain = _text_msg("m-plain", "hello")
    backend = _Backend(
        {"t1": [target, reply, plain]}, {("t1", "a-target"): target_path}
    )
    app = _app(backend)
    async with app.run_test(size=(100, 40)) as pilot:
        await _open(app, pilot)
        await _wait_widget(app, pilot, "m-reply")
        await _wait_widget(app, pilot, "m-plain")
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await pilot.pause(0.1)

        # Up with nothing selected picks the newest message (m-plain, not a
        # reply): the status must not mention "g goes to the original".
        app._selection_state.message_cursor_id = None
        await pilot.press("up")
        await pilot.pause(0.2)
        status = _status_text(app)
        assert app._selection_state.message_cursor_id == "m-plain", f"cursor: {app._selection_state.message_cursor_id}"
        assert "g goes to the original" not in status, f"status: {status!r}"

        # Reorder so the reply is newest, then Up selects it: hint appears.
        app._selection_state.message_cursor_id = None
        app._current_messages = [target, plain, reply]
        app._controllers.reply_thumbnails._index_reply_targets(app._current_messages)
        app._controllers.messages._refresh_message_render(force=True)
        await pilot.pause(0.2)
        view.focus()
        await pilot.press("up")
        await pilot.pause(0.2)
        status = _status_text(app)
        assert app._selection_state.message_cursor_id == "m-reply", f"cursor: {app._selection_state.message_cursor_id}"
        assert "g goes to the original" in status, f"status: {status!r}"


# ----------------------------------------------------------------------
# 21. The reply target changes: strip and quote update in place
# ----------------------------------------------------------------------


async def test_reply_target_change_updates_strip_and_quote_same_widget(tmp_path) -> None:
    """When reply_to points to a different photo, the row updates in place."""
    p1 = _png(tmp_path / "p1.png", (64, 48), (200, 30, 30))
    p2 = _png(tmp_path / "p2.png", (64, 48), (30, 30, 200))
    t1 = _photo("m-t1", "a1", p1)  # generated caption -> quote "Photo"
    t2 = _photo("m-t2", "a2", p2, text="a real caption")  # real text -> quote shows it
    reply = _text_msg(
        "m-reply", "nice",
        reply_to=ReplyTo(sender="Ann", text="old", id="m-t1"),
    )
    backend = _Backend(
        {"t1": [t1, t2, reply]},
        {("t1", "a1"): p1, ("t1", "a2"): p2},
    )
    app = _app(backend)
    async with app.run_test(size=(100, 40)) as pilot:
        await _open(app, pilot)
        widget = await _wait_widget(app, pilot, "m-reply")
        await _wait_strip_image(pilot, widget)
        widget_obj = widget
        strip = widget._reply_thumb_strip
        assert strip is not None
        img1 = strip.slots[0]._image
        assert img1 is not None
        assert _color_close(_dominant_color(img1), (200, 30, 30))
        quote_before = _plain(_quote_rows(widget)[0])

        # Point the reply at the other photo and refresh.
        reply.reply_to = ReplyTo(sender="Ann", text="new", id="m-t2")
        app._current_messages = [t1, t2, reply]
        app._controllers.reply_thumbnails._index_reply_targets(app._current_messages)
        app._controllers.messages._refresh_message_render(force=True)

        # Same row widget, new picture and new quote text.
        await _until(
            pilot,
            lambda: (
                widget._reply_thumb_strip is not None
                and widget._reply_thumb_strip.slots[0]._image is not None
                and _color_close(
                    _dominant_color(widget._reply_thumb_strip.slots[0]._image),
                    (30, 30, 200),
                )
            ),
            timeout=10,
        )
        assert _find_widget(app, "m-reply") is widget_obj
        quote_after = _plain(_quote_rows(widget)[0])
        assert quote_after != quote_before, (
            f"quote did not change: {quote_before!r}"
        )


# ----------------------------------------------------------------------
# 22. Rows mounted far outside the screen have no image after opening
# ----------------------------------------------------------------------


async def test_offscreen_rows_have_no_image_after_open(tmp_path) -> None:
    """120 messages with photo replies spread out: off-screen slots stay empty."""
    target_path = _png(tmp_path / "target.png", (64, 48), (200, 30, 30))
    target = _photo("m-target", "a-target", target_path)
    messages: list[Message] = [target]
    attachments: dict[tuple[str, str], Path] = {("t1", "a-target"): target_path}
    # Spread photo replies every 10 messages across 120 messages.
    for i in range(120):
        if i % 10 == 5:
            messages.append(
                _text_msg(
                    f"m-r{i}", f"reply {i}",
                    reply_to=ReplyTo(sender="Ann", text="x", id="m-target"),
                )
            )
        else:
            messages.append(_text_msg(f"m-pad-{i}", f"pad {i}"))
    backend = _Backend({"t1": messages}, attachments)
    app = _app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        view = app.query_one("#conversation", ConversationView)
        # Give the app a moment to mount rows and start decodes, but do not
        # wait for all images: far off-screen rows must not get pictures.
        await pilot.pause(0.5)
        app._controllers.viewport._recompute_media_wanted()
        await pilot.pause(0.3)
        scroll_y = view.scroll_offset.y
        viewport_height = (
            view.scrollable_content_region.height
            or view.content_region.height
            or view.size.height
        )
        # Same extended window the app uses for wanting media.
        extended_top = scroll_y - 1.5 * viewport_height
        extended_bottom = scroll_y + 2.5 * viewport_height
        for key, widget in app._resources._message_widgets.items():
            if widget._tile_mode:
                continue
            strip = widget._reply_thumb_strip
            if strip is None:
                continue
            region = app._view_region(widget)
            if region.height <= 0:
                continue
            # Far outside the extended window: no image in any slot.
            if region.y >= extended_bottom or region.bottom <= extended_top:
                for slot in strip.slots:
                    assert slot._image is None, (
                        f"far off-screen row {key[0]} holds an image"
                    )


# ----------------------------------------------------------------------
# 23. Quote rows at 40 columns: long text stays 1 row, link+title stays 2
# ----------------------------------------------------------------------


async def test_quote_rows_at_40_columns_plain_and_group(tmp_path) -> None:
    """At 40 columns the quote widget keeps exactly 1 or 2 rows.

    A very long text target yields 1 row; a link target with a title yields
    2 rows.  Both hold in a plain row and in a MediaGroup.
    """
    long_text = "word " * 80  # far longer than 40 columns
    # User text line, then URL, then title: rows = [user text, link+title].
    link_text = (
        "Check this out\n"
        "https://example.com/some/page\n"
        "An example title for the link"
    )
    t_long = _text_msg("m-long", long_text)
    r_long = _text_msg(
        "m-r-long", "reply",
        reply_to=ReplyTo(sender="Ann", text=long_text[:120], id="m-long"),
    )
    t_link = _text_msg("m-link", link_text)
    r_link = _text_msg(
        "m-r-link", "reply",
        reply_to=ReplyTo(sender="Ann", text=link_text[:120], id="m-link"),
    )
    # MediaGroup replies: two photos under one id, each replying.
    gp1 = _png(tmp_path / "gp1.png", (64, 48), (200, 30, 30))
    gp2 = _png(tmp_path / "gp2.png", (64, 48), (30, 200, 30))
    g_long_1 = _photo(
        "m-g-long", "ga1", gp1,
        reply_to=ReplyTo(sender="Ann", text=long_text[:120], id="m-long"),
    )
    g_long_2 = _photo(
        "m-g-long", "ga2", gp2,
        reply_to=ReplyTo(sender="Ann", text=long_text[:120], id="m-long"),
    )
    g_link_1 = _photo(
        "m-g-link", "gb1", gp1,
        reply_to=ReplyTo(sender="Ann", text=link_text[:120], id="m-link"),
    )
    g_link_2 = _photo(
        "m-g-link", "gb2", gp2,
        reply_to=ReplyTo(sender="Ann", text=link_text[:120], id="m-link"),
    )
    backend = _Backend(
        {"t1": [t_long, r_long, t_link, r_link, g_long_1, g_long_2, g_link_1, g_link_2]},
        {("t1", "ga1"): gp1, ("t1", "ga2"): gp2, ("t1", "gb1"): gp1, ("t1", "gb2"): gp2},
    )
    app = _app(backend)
    async with app.run_test(size=(40, 40)) as pilot:
        await _open(app, pilot)
        await pilot.pause(0.3)

        # Plain row: long text target -> exactly 1 row.
        w_long = await _wait_widget(app, pilot, "m-r-long")
        quote_long = _quote_rows(w_long)[0]
        assert quote_long.region.height == 1, (
            f"long quote height: {quote_long.region.height}"
        )

        # Plain row: link target with title -> exactly 2 rows.
        w_link = await _wait_widget(app, pilot, "m-r-link")
        quote_link = _quote_rows(w_link)[0]
        assert quote_link.region.height == 2, (
            f"link quote height: {quote_link.region.height}"
        )

        # MediaGroup: long text target -> exactly 1 row.
        await _until(pilot, lambda: len(app._resources._media_groups) >= 2)
        groups = {g.tile_keys[0][0]: g for g in app._resources._media_groups if g.tile_keys}
        g_long = groups.get("m-g-long")
        assert g_long is not None, "no group for m-g-long"
        assert g_long._quote.display
        assert g_long._quote.region.height == 1, (
            f"group long quote height: {g_long._quote.region.height}"
        )

        # MediaGroup: link target with title -> exactly 2 rows.
        g_link = groups.get("m-g-link")
        assert g_link is not None, "no group for m-g-link"
        assert g_link._quote.display
        assert g_link._quote.region.height == 2, (
            f"group link quote height: {g_link._quote.region.height}"
        )
