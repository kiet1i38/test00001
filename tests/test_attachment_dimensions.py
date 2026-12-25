"""Non-UI tests for attachment pixel dimensions."""

from __future__ import annotations

import io

import pytest

from m_tui.demo import DemoBackend
from m_tui.models import Message
from m_tui.protocol import ProtocolBackend


def test_message_dimensions_are_appended_and_affect_equality() -> None:
    legacy = Message("sender", "text", "attachment", "message", False, None, [], False, "image", 123, 456)
    assert legacy.attachment_width == 0
    assert legacy.attachment_height == 0
    with_dimensions = Message(
        "sender", "text", "attachment", "message", False, None, [], False,
        "image", 123, 456, 640, 480,
    )
    assert with_dimensions.attachment_width == 640
    assert with_dimensions.attachment_height == 480
    assert legacy != with_dimensions
    assert Message("sender", "text") != Message("sender", "text", attachment_width=1, attachment_height=1)


def test_protocol_parses_dimension_pair() -> None:
    message = ProtocolBackend("unused")._parse_message(
        {
            "sender": "sender",
            "text": "media",
            "attachment_width": 640,
            "attachment_height": 480,
        }
    )
    assert (message.attachment_width, message.attachment_height) == (640, 480)


@pytest.mark.parametrize(
    "width,height",
    [
        (None, None),
        (640, None),
        (None, 480),
        (True, 480),
        (640, False),
        (1.5, 480),
        (640, 2.5),
        ("640", 480),
        (640, "480"),
        (-1, 480),
        (640, -1),
        (0, 480),
        (640, 0),
        (20001, 480),
        (640, 20001),
        (10**100, 480),
        (640, 10**100),
        ([], 480),
        (640, {}),
    ],
)
def test_protocol_treats_malformed_dimensions_as_unknown(width, height) -> None:
    item = {"sender": "sender", "text": "media"}
    if width is not None:
        item["attachment_width"] = width
    if height is not None:
        item["attachment_height"] = height
    message = ProtocolBackend("unused")._parse_message(item)
    assert (message.attachment_width, message.attachment_height) == (0, 0)


def test_protocol_accepts_dimension_boundaries() -> None:
    for width, height in ((1, 1), (20000, 20000)):
        message = ProtocolBackend("unused")._parse_message(
            {
                "sender": "sender",
                "text": "media",
                "attachment_width": width,
                "attachment_height": height,
            }
        )
        assert (message.attachment_width, message.attachment_height) == (width, height)


async def test_demo_dimensions_and_unsend_cleanup(tmp_path) -> None:
    backend = DemoBackend()
    await backend.start()
    try:
        messages = await backend.messages("design")
        photo = next(message for message in messages if message.attachment_kind == "image")
        assert (photo.attachment_width, photo.attachment_height) == (1200, 800)
        animation = next(
            message for message in messages
            if message.attachment_kind == "video" and message.text.endswith("flow.gif")
        )
        assert (animation.attachment_width, animation.attachment_height) == (64, 48)
        for message in messages:
            if message.text.endswith("demo.mp4"):
                assert (message.attachment_width, message.attachment_height) == (640, 360)

        from PIL import Image

        buffer = io.BytesIO()
        Image.new("RGB", (3, 2)).save(buffer, format="PNG")
        path = tmp_path / "image.png"
        path.write_bytes(buffer.getvalue())
        await backend.send_attachment("design", str(path), image=True)
        sent = (await backend.messages("design"))[-1]
        assert (sent.attachment_width, sent.attachment_height) == (3, 2)
        await backend.unsend("design", sent.id)
        unsent = (await backend.messages("design"))[-1]
        assert (unsent.attachment_width, unsent.attachment_height) == (0, 0)
    finally:
        await backend.close()
