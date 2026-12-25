"""Reply quotes show UI labels, never backend-generated captions.

A reply target that came from the network carries the raw caption
("Shared an image: image.jpg"); every reply line must render the short
label ("Photo") instead.  Real captions pass through unchanged.  Only the
display is transformed: the stored ``ReplyTo`` keeps the network text.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from PIL import Image as PILImage
from textual.widgets import Static

from m_tui.app import ConversationView, MessageWidget, MessengerApp
from m_tui.models import Conversation, Message, ReplyTo


# ----------------------------------------------------------------------
# Fakes
# ----------------------------------------------------------------------


class _Backend:
    def __init__(self, messages: list[Message], attachments: dict[str, Path]) -> None:
        self.message_data = list(messages)
        self.attachments = attachments

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def conversations(self) -> list[Conversation]:
        return [Conversation("t1", "Ann", "x")]

    async def messages(self, thread_id: str) -> list[Message]:
        return list(self.message_data)

    async def download(self, thread_id: str, attachment_id: str, path: str) -> None:
        await asyncio.sleep(0)
        Path(path).write_bytes(self.attachments[attachment_id].read_bytes())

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


def _png(path: Path, size: tuple[int, int] = (32, 24)) -> Path:
    PILImage.new("RGB", size, (40, 80, 120)).save(path, format="PNG")
    return path


def _photo(
    message_id: str,
    attachment_id: str,
    path: Path,
    *,
    reply_to: ReplyTo | None = None,
    timestamp_ms: int = 0,
) -> Message:
    return Message(
        sender="Ann",
        text=f"Shared an image: {path.name}",
        id=message_id,
        attachment_id=attachment_id,
        attachment_kind="image",
        attachment_size=path.stat().st_size,
        reply_to=reply_to,
        timestamp_ms=timestamp_ms,
    )


def _app(backend: _Backend) -> MessengerApp:
    app = MessengerApp(backend, demo=True, inline_audio_output="null")
    app.AUTO_REFRESH_SECONDS = 60.0
    return app


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------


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
    """The rendered text of a Static, without markup or styling."""
    content = static.content
    return getattr(content, "plain", None) or str(content)


def _single(widget: MessageWidget, css_class: str) -> Static:
    matches = [child for child in widget.children if child.has_class(css_class)]
    assert len(matches) == 1, f"expected one .{css_class} row, got {matches}"
    return matches[0]


async def _widget(app: MessengerApp, pilot, message_id: str, attachment_id: str):
    await _until(
        pilot, lambda: (message_id, attachment_id, 0) in app._resources._message_widgets
    )
    return app._resources._message_widgets[(message_id, attachment_id, 0)]


async def _quote(pilot, widget: MessageWidget) -> str:
    """The rendered reply quote of one message row, once it is mounted."""
    await _until(
        pilot, lambda: any(c.has_class("reply-quote") for c in widget.children)
    )
    return _plain(_single(widget, "reply-quote"))


# ----------------------------------------------------------------------
# Tests
# ----------------------------------------------------------------------


async def test_reply_to_generated_caption_shows_photo(tmp_path) -> None:
    path = _png(tmp_path / "image.jpg")
    message = _photo(
        "m1",
        "a1",
        path,
        reply_to=ReplyTo(sender="Ann", text="Shared an image: image.jpg"),
    )
    app = _app(_Backend([message], {"a1": path}))
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _widget(app, pilot, "m1", "a1")
        quote = await _quote(pilot, widget)
        assert quote == "Reply to Ann: Photo"
        assert "Shared an image" not in quote
        assert "image.jpg" not in quote
        # The stored reply target keeps the network text.
        assert widget.message.reply_to == ReplyTo(
            sender="Ann", text="Shared an image: image.jpg"
        )


async def test_reply_to_real_caption_is_unchanged(tmp_path) -> None:
    path = _png(tmp_path / "beach.jpg")
    message = _photo(
        "m1",
        "a1",
        path,
        reply_to=ReplyTo(sender="Ann", text="Sunset at the beach"),
    )
    app = _app(_Backend([message], {"a1": path}))
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        widget = await _widget(app, pilot, "m1", "a1")
        assert await _quote(pilot, widget) == "Reply to Ann: Sunset at the beach"


async def test_album_group_quote_shows_photo(tmp_path) -> None:
    first = _png(tmp_path / "one.jpg")
    second = _png(tmp_path / "two.jpg", size=(24, 24))
    reply = ReplyTo(sender="Ann", text="Shared an image: image.jpg")
    # One message with two attachments is an album: the parts always group.
    messages = [
        _photo("alb", "a1", first, reply_to=reply),
        _photo("alb", "a2", second, reply_to=reply),
    ]
    app = _app(_Backend(messages, {"a1": first, "a2": second}))
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        await _until(pilot, lambda: bool(app._resources._media_groups))
        group = app._resources._media_groups[0]
        await _until(
            pilot, lambda: any(c.has_class("group-quote") for c in group.children)
        )
        quotes = [c for c in group.children if c.has_class("group-quote")]
        assert len(quotes) == 1
        quote = _plain(quotes[0])
        assert quote == "Reply to Ann: Photo"
        assert "Shared an image" not in quote
        assert "image.jpg" not in quote


async def test_composer_reply_bar_shows_photo(tmp_path) -> None:
    path = _png(tmp_path / "image.jpg")
    message = _photo("m1", "a1", path)
    app = _app(_Backend([message], {"a1": path}))
    async with app.run_test(size=(80, 24)) as pilot:
        await _open(app, pilot)
        await _widget(app, pilot, "m1", "a1")
        # A reply target restored from the network still carries the caption.
        app._composer_state.reply_target = (
            "t1",
            "m1",
            ReplyTo(sender="Ann", text="Shared an image: image.jpg"),
        )
        app._controllers.composer._update_reply_bar()
        await pilot.pause(0.05)
        bar = app.query_one("#reply-bar", Static)
        assert bar.has_class("visible")
        text = _plain(bar)
        assert text == "Replying to Ann: Photo"
        assert "Shared an image" not in text
        assert "image.jpg" not in text

        # A real caption is shown exactly as written.
        app._composer_state.reply_target = (
            "t1",
            "m1",
            ReplyTo(sender="Ann", text="Sunset at the beach"),
        )
        app._controllers.composer._update_reply_bar()
        await pilot.pause(0.05)
        assert _plain(bar) == "Replying to Ann: Sunset at the beach"
        assert app.query_one("#conversation", ConversationView) is not None
