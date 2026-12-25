"""Tests for the offline DemoBackend."""

from __future__ import annotations

import pytest

from m_tui.demo import YOU, DemoBackend
from m_tui.models import (
    BackendClosedError,
    BackendError,
    Conversation,
    Message,
    Reaction,
    ReplyTo,
)


@pytest.fixture
async def backend():
    b = DemoBackend()
    await b.start()
    yield b
    await b.close()


async def test_seed_conversations(backend):
    convs = await backend.conversations()
    assert len(convs) >= 3
    assert all(isinstance(c, Conversation) for c in convs)
    ids = [c.id for c in convs]
    assert len(ids) == len(set(ids)), "conversation ids must be unique"
    assert all(c.id and c.title for c in convs)


async def test_messages_for_known_thread(backend):
    convs = await backend.conversations()
    msgs = await backend.messages(convs[0].id)
    assert len(msgs) >= 1
    assert all(isinstance(m, Message) for m in msgs)
    assert all(m.sender and m.text for m in msgs)


async def test_messages_unknown_thread_returns_empty(backend):
    assert await backend.messages("no-such-thread") == []


async def test_send_appends_you_message_and_updates_preview(backend):
    target = (await backend.conversations())[0]
    before = await backend.messages(target.id)

    await backend.send(target.id, "on my way")

    after = await backend.messages(target.id)
    assert len(after) == len(before) + 1
    assert after[-1] == Message(
        sender="You", text="on my way", id="msg-alice-1", from_me=True
    )
    assert after[-1].sender == YOU

    updated = [c for c in await backend.conversations() if c.id == target.id][0]
    assert updated.preview == "on my way"


async def test_send_unknown_thread_raises(backend):
    with pytest.raises(KeyError):
        await backend.send("no-such-thread", "hi")


async def test_send_empty_text_raises(backend):
    target = (await backend.conversations())[0]
    with pytest.raises(ValueError):
        await backend.send(target.id, "   ")


async def test_operations_before_start_raise():
    b = DemoBackend()
    with pytest.raises(BackendClosedError):
        await b.conversations()


async def test_close_is_idempotent_and_blocks_operations(backend):
    await backend.close()
    await backend.close()
    with pytest.raises(BackendClosedError):
        await backend.conversations()
    with pytest.raises(BackendClosedError):
        await backend.messages("alice")
    with pytest.raises(BackendClosedError):
        await backend.send("alice", "hi")


async def test_reply_uses_stable_target_and_bounded_preview(backend):
    original = (await backend.messages("alice"))[0]
    await backend.reply("alice", original.id, "reply text")

    reply = (await backend.messages("alice"))[-1]
    assert reply.id
    assert reply.id != original.id
    assert reply.from_me
    assert reply.reply_to == ReplyTo(
        sender=original.sender, text=original.text[:120], id=original.id
    )


async def test_reaction_add_change_and_remove(backend):
    original = (await backend.messages("alice"))[0]
    await backend.react("alice", original.id, "👍")
    message = (await backend.messages("alice"))[0]
    assert message.reactions == [Reaction(emoji="👍", count=1, mine=True)]

    await backend.react("alice", original.id, "🙃")
    message = (await backend.messages("alice"))[0]
    assert message.reactions == [Reaction(emoji="🙃", count=1, mine=True)]

    await backend.react("alice", original.id, "")
    message = (await backend.messages("alice"))[0]
    assert message.reactions == []


async def test_unsend_is_own_only_and_makes_target_non_actionable(backend):
    messages = await backend.messages("alice")
    own = next(message for message in messages if message.from_me)
    other = next(message for message in messages if not message.from_me)

    with pytest.raises(BackendError, match="own"):
        await backend.unsend("alice", other.id)
    await backend.unsend("alice", own.id)

    unsent = next(message for message in await backend.messages("alice") if message.id == own.id)
    assert unsent.unsent
    assert unsent.text == ""
    assert unsent.attachment_id == ""
    assert unsent.reactions == []
    with pytest.raises(BackendError, match="unsent"):
        await backend.react("alice", own.id, "👍")
    with pytest.raises(BackendError, match="unknown"):
        await backend.reply("alice", "missing-message", "hello")


# -- demo media (D) ----------------------------------------------------------


async def test_demo_seed_includes_photo_and_video(backend):
    """Demo backend seeds a photo and a video in the design thread."""
    msgs = await backend.messages("design")
    kinds = {m.attachment_kind for m in msgs if m.attachment_id}
    assert "image" in kinds
    assert "video" in kinds
    for m in msgs:
        if m.attachment_id:
            assert m.attachment_size > 0


async def test_demo_send_attachment_sets_kind_and_size(backend, tmp_path):
    from tests.test_attachments import JPEG_BYTES

    src = tmp_path / "photo.jpg"
    src.write_bytes(JPEG_BYTES)
    await backend.send_attachment("alice", str(src), image=True)
    msgs = await backend.messages("alice")
    last = msgs[-1]
    assert last.attachment_kind == "image"
    assert last.attachment_size == len(JPEG_BYTES)


async def test_demo_send_file_sets_file_kind(backend, tmp_path):
    src = tmp_path / "doc.txt"
    src.write_bytes(b"hello")
    await backend.send_attachment("alice", str(src), image=False)
    msgs = await backend.messages("alice")
    last = msgs[-1]
    assert last.attachment_kind == "file"
    assert last.attachment_size == 5


async def test_demo_unsend_clears_attachment_fields(backend, tmp_path):
    from tests.test_attachments import JPEG_BYTES

    src = tmp_path / "photo.jpg"
    src.write_bytes(JPEG_BYTES)
    await backend.send_attachment("alice", str(src), image=True)
    msgs = await backend.messages("alice")
    target = msgs[-1]
    assert target.attachment_kind == "image"
    await backend.unsend("alice", target.id)
    msgs = await backend.messages("alice")
    unsent = next(m for m in msgs if m.id == target.id)
    assert unsent.unsent
    assert unsent.attachment_kind == ""
    assert unsent.attachment_size == 0
    assert unsent.attachment_id == ""
