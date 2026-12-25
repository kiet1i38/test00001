"""Contracts between model state, pure rendering and serialized transport."""

import asyncio

from m_tui.models import Message
from m_tui.rendering.changes import removed_attachments
from m_tui.rendering.widget_keys import compute_widget_keys
from m_tui.services.send import deliver
from m_tui.services.session import SessionController
from m_tui.state.composer import ComposerState
from m_tui.state.lifecycle import LifecycleState


def test_occurrence_keys_and_partial_album_removal():
    def part(mid, aid, unsent=False):
        return Message("sender", "", id=mid, attachment_id=aid, unsent=unsent)

    original = [part("a", "1"), part("a", "2"), part("a", "2"), part("b", "3")]
    entries = compute_widget_keys(original)
    assert [row[1:] for row in entries] == [
        (("a", "1", 0), 0, 3),
        (("a", "2", 0), 1, 3),
        (("a", "2", 1), 2, 3),
        (("b", "3", 0), 0, 1),
    ]
    assert list(removed_attachments(original, [part("a", "1", True), original[1]])) == [original[0]]
    assert list(removed_attachments(original, [])) == []


async def test_switch_during_start_cancels_delivery_without_relocking():
    started, resume = asyncio.Event(), asyncio.Event()

    class Backend:
        async def start(self):
            started.set()
            await resume.wait()

    session = SessionController(Backend(), asyncio.Lock(), LifecycleState())
    token = 1
    calls = []

    async def attempt(backend):
        calls.append(backend)

    async with asyncio.timeout(3):
        task = asyncio.create_task(deliver(session, lambda: token == 1, attempt))
        await started.wait()
        token += 1
        resume.set()
        assert (await task).cancelled
        assert not calls
        assert not session.lock.locked()
        assert (await deliver(session, lambda: True, attempt)).error is None
        assert calls == [session.backend]


def test_separate_sessions_do_not_share_drafts():
    first, second = ComposerState(), ComposerState()
    first.drafts["chat"] = "not shared"
    assert not second.drafts
