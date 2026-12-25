"""Composer Meta AI completion, and the labels of your own sent view-once items.

Everything here is invented: a fake backend serves the message rows and records
what the app asked of it, so a Tab or an ``o`` that reached the wire would be
visible.  Nothing in these tests opens a network connection.
"""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path

import pytest
from textual.widgets import Input, Static

from m_tui import meta_ai
from m_tui.app import MessengerApp, _sent_view_once_text
from m_tui.models import (
    Conversation,
    HistoryResult,
    Message,
    RestoreResult,
)

QUESTION_HINT = "Enter asks Meta AI and shares this message with Meta"
TAB_HINT = "Tab completes @Meta AI"
COMPLETED = "@Meta AI "

# What the helper reports for items you sent, opened or not, once or replay.
SENT_LABELS = (
    "[View-once photo sent]",
    "[View-once video sent]",
    "[Replay photo sent]",
    "[Replay video sent]",
    "[View-once photo sent: opened]",
    "[View-once video sent: opened]",
    "[Replay photo sent: opened]",
    "[Replay video sent: opened]",
)


class _Backend:
    """Fake backend that records every outgoing call."""

    def __init__(self, threads: dict[str, list[Message]]) -> None:
        self.threads = threads
        self.sends: list[tuple[str, str]] = []
        self.attachments: list[tuple[str, str]] = []
        self.view_once_opens: list[tuple[str, str]] = []
        # What the helper reported after an earlier request, drained on refresh.
        self.notices: list[str] = []

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    def take_notices(self) -> list[str]:
        notices, self.notices = self.notices, []
        return notices

    async def conversations(self) -> list[Conversation]:
        return [Conversation(t, t.upper(), "") for t in self.threads]

    async def messages(self, thread_id: str) -> list[Message]:
        return copy.deepcopy(self.threads.get(thread_id, []))

    async def send(self, thread_id: str, text: str) -> None:
        self.sends.append((thread_id, text))

    async def reply(self, thread_id: str, message_id: str, text: str) -> None:
        pass

    async def react(self, thread_id: str, message_id: str, emoji: str) -> None:
        pass

    async def unsend(self, thread_id: str, message_id: str) -> None:
        pass

    async def send_attachment(
        self, thread_id: str, path: str, *, image: bool, view_once: str = ""
    ) -> None:
        self.attachments.append((thread_id, path))

    async def download(self, thread_id: str, attachment_id: str, path: str) -> None:
        pass

    async def load_history(self, thread_id: str) -> HistoryResult:
        return HistoryResult(status="end")

    async def restore_history(self, pin: str | None = None) -> RestoreResult:
        return RestoreResult(status="done")

    async def open_view_once(self, thread_id: str, message_id: str):
        self.view_once_opens.append((thread_id, message_id))
        raise AssertionError("no sent view-once row may reach the helper")


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------


def _app(backend: _Backend) -> MessengerApp:
    app = MessengerApp(backend, demo=True, inline_audio_output="null")
    app.AUTO_REFRESH_SECONDS = 60.0
    return app


async def _until(pilot, predicate, timeout: float = 10.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause(0.02)
            await asyncio.sleep(0.005)


def _plain(widget: Static) -> str:
    content = widget.content
    return getattr(content, "plain", None) or str(content)


def _status(app: MessengerApp) -> str:
    return _plain(app.query_one("#status", Static))


def _shortcuts(app: MessengerApp) -> str:
    return _plain(app.query_one("#shortcuts", Static))


async def _open(app: MessengerApp, pilot, thread: str = "t1") -> None:
    await pilot.pause(0.05)
    await app._open_conversation(thread)
    await _until(
        pilot,
        lambda: app._conversation_state.rendered_thread_id == thread and not app._conversation_state.loading_messages,
    )


async def _composer(app: MessengerApp, pilot, value: str) -> Input:
    composer = app.query_one("#composer", Input)
    composer.focus()
    composer.value = value
    composer.cursor_position = len(value)
    await pilot.pause(0.05)
    return composer


async def _select_latest(app: MessengerApp, pilot) -> str:
    target = app._current_messages[-1].id
    await pilot.press("up")
    await _until(pilot, lambda: app._selection_state.message_cursor_id == target)
    return target


# ----------------------------------------------------------------------
# The completion rules
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "typed",
    ["@", "@M", "@Me", "@Met", "@Meta", "@Meta ", "@Meta A", "@MetaAI", "@MetaAI "],
)
def test_a_partial_mention_completes(typed: str) -> None:
    assert meta_ai.completion(typed) == COMPLETED


@pytest.mark.parametrize(
    "typed",
    [
        "",
        "hello",
        "hi @Met",
        "@Meta AI ",  # already complete
        "@Meta AI what is this",  # a question is being typed
        "@Met friend",
        "@someone",
        " @Met",
    ],
)
def test_other_text_does_not_complete(typed: str) -> None:
    assert meta_ai.completion(typed) == ""


def test_the_hint_follows_the_typed_text() -> None:
    assert meta_ai.composer_hint("@") == TAB_HINT
    assert meta_ai.composer_hint("@MetaAI ") == TAB_HINT
    assert meta_ai.composer_hint("@Meta AI hello") == QUESTION_HINT
    assert meta_ai.composer_hint("@MetaAI hello") == QUESTION_HINT
    assert meta_ai.composer_hint("  @Meta AI hello") == QUESTION_HINT
    assert meta_ai.composer_hint("@Meta AI\thello") == QUESTION_HINT
    assert meta_ai.composer_hint("@Meta AI ") == ""
    assert meta_ai.composer_hint("hello") == ""


# The prompts the helper recognises, spelled the way its own prefix check
# accepts them.  Anything else keeps the ordinary send.
PROMPTS = (
    "@Meta AI what is this",
    "@MetaAI what is this",
    "@meta ai what is this",  # the comparison is case insensitive
    "  @Meta AI what is this",  # leading whitespace is ignored
    "\t@MetaAI what is this",
    "@Meta AI\twhat is this",  # any whitespace separates the question
    "@Meta AI\nwhat is this",
    "@MetaAI  what is this",
    "@Meta AI x",
)

NOT_PROMPTS = (
    "",
    "hello",
    "@Meta AI",  # the mention needs a question
    "@Meta AI ",
    "@Meta AI \t ",
    "@Meta AIX what is this",  # the mention must be the whole leading token
    "@MetaAIX what is this",
    "@Meta AIwhat is this",
    "@Met what is this",  # a partial mention is not a mention
    "hi @Meta AI what is this",
    "bob@Meta AI what is this",
    " @Meta AIX what is this",
)


@pytest.mark.parametrize("typed", PROMPTS)
def test_a_meta_ai_prompt_is_recognised(typed: str) -> None:
    assert meta_ai.has_question(typed)


@pytest.mark.parametrize("typed", NOT_PROMPTS)
def test_other_text_is_not_a_meta_ai_prompt(typed: str) -> None:
    assert not meta_ai.has_question(typed)


# ----------------------------------------------------------------------
# Tab in the composer
# ----------------------------------------------------------------------


async def test_tab_completes_a_partial_mention_without_sending() -> None:
    backend = _Backend({"t1": [Message(sender="Ann", text="hi", id="m1")]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        composer = await _composer(app, pilot, "@Met")

        await pilot.press("tab")
        await pilot.pause(0.05)

        assert composer.value == COMPLETED
        assert composer.cursor_position == len(COMPLETED)
        assert app.focused is composer
        assert backend.sends == []


async def test_tab_on_a_complete_mention_keeps_ordinary_navigation() -> None:
    backend = _Backend({"t1": [Message(sender="Ann", text="hi", id="m1")]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        composer = await _composer(app, pilot, COMPLETED)

        await pilot.press("tab")
        await pilot.pause(0.05)

        assert composer.value == COMPLETED
        assert app.focused is not composer
        assert backend.sends == []


async def test_tab_on_plain_text_keeps_ordinary_navigation() -> None:
    backend = _Backend({"t1": [Message(sender="Ann", text="hi", id="m1")]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        composer = await _composer(app, pilot, "hello")

        await pilot.press("tab")
        await pilot.pause(0.05)

        assert composer.value == "hello"
        assert app.focused is not composer


async def test_the_completion_is_a_visible_hint() -> None:
    backend = _Backend({"t1": [Message(sender="Ann", text="hi", id="m1")]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _composer(app, pilot, "@")
        await _until(pilot, lambda: TAB_HINT in _shortcuts(app))

        # Completing it removes the offer; the mention needs a question now.
        await pilot.press("tab")
        await _until(pilot, lambda: TAB_HINT not in _shortcuts(app))
        assert app.query_one("#composer", Input).value == COMPLETED


async def test_a_meta_ai_question_says_what_enter_does() -> None:
    backend = _Backend({"t1": [Message(sender="Ann", text="hi", id="m1")]})
    app = _app(backend)
    async with app.run_test(size=(110, 32)) as pilot:
        await _open(app, pilot)
        await _composer(app, pilot, "@Meta AI what is this?")
        await _until(pilot, lambda: QUESTION_HINT in _shortcuts(app))

        # An ordinary message says nothing about Meta AI.
        composer = app.query_one("#composer", Input)
        composer.value = "what is this?"
        await _until(pilot, lambda: QUESTION_HINT not in _shortcuts(app))


async def test_the_mention_alone_shows_no_hint() -> None:
    backend = _Backend({"t1": [Message(sender="Ann", text="hi", id="m1")]})
    app = _app(backend)
    async with app.run_test(size=(110, 32)) as pilot:
        await _open(app, pilot)
        await _composer(app, pilot, COMPLETED)
        await pilot.pause(0.05)

        assert QUESTION_HINT not in _shortcuts(app)
        assert TAB_HINT not in _shortcuts(app)


@pytest.mark.parametrize("size", [(120, 34), (60, 16)])
async def test_the_notice_shows_next_to_staged_attachments(tmp_path: Path, size) -> None:
    """Staging moves Enter to the batch send, so the notice must still show."""
    backend = _Backend({"t1": [Message(sender="Ann", text="hi", id="m1")]})
    app = _app(backend)
    note = tmp_path / "notes.txt"
    note.write_text("doc", encoding="utf-8")
    async with app.run_test(size=size) as pilot:
        await _open(app, pilot)
        app._controllers.attachments._stage_paths_for_thread("t1", [note])
        await pilot.pause(0.05)
        assert app._staging.has_items("t1")

        await _composer(app, pilot, "@Meta AI why is this?")
        await _until(pilot, lambda: QUESTION_HINT in _shortcuts(app))
        # The staging line keeps its own wording beside the notice.
        assert "Enter send" in _shortcuts(app)
        assert "Backspace on empty box removes last" in _shortcuts(app)

        # An ordinary prompt leaves the staging line alone.
        await _composer(app, pilot, "why is this?")
        await _until(pilot, lambda: QUESTION_HINT not in _shortcuts(app))
        assert "Enter send" in _shortcuts(app)


async def test_a_failed_meta_ai_summon_is_shown_after_the_refresh() -> None:
    """The message was sent, so the failure is a notice, not a send error."""
    backend = _Backend({"t1": [Message(sender="Ann", text="hi", id="m1")]})
    backend.notices.append("Message sent, but Meta AI could not be asked.")
    app = _app(backend)
    async with app.run_test(size=(110, 32)) as pilot:
        await _open(app, pilot)
        await app._controllers.refresh._refresh_all()
        await pilot.pause(0.05)

        assert "Message sent, but Meta AI could not be asked." in _status(app)
        # Shown once: the helper sent one notice and the app keeps none.
        assert backend.notices == []


# ----------------------------------------------------------------------
# Your own sent view-once labels
# ----------------------------------------------------------------------


@pytest.mark.parametrize("label", SENT_LABELS)
def test_every_sent_label_explains_that_it_is_recipient_only(label: str) -> None:
    message = Message(sender="You", text=label, id="m", from_me=True)
    note = _sent_view_once_text(message)
    assert "recipient-only" in note
    assert "original file" in note
    assert "no attachment" not in note


@pytest.mark.parametrize("label", SENT_LABELS)
def test_a_received_row_with_the_same_text_gets_no_note(label: str) -> None:
    message = Message(sender="Ann", text=label, id="m")
    assert _sent_view_once_text(message) == ""


def test_ordinary_messages_get_no_note() -> None:
    own = Message(sender="You", text="hi", id="m", from_me=True)
    assert _sent_view_once_text(own) == ""
    received_label = Message(
        sender="You",
        text="[View-once photo: open in Messenger]",
        id="m",
        from_me=True,
    )
    assert _sent_view_once_text(received_label) == ""


async def test_o_explains_recipient_only_on_your_sent_photo() -> None:
    sent = Message(
        sender="You", text="[View-once photo sent]", id="m1", from_me=True
    )
    backend = _Backend({"t1": [sent]})
    app = _app(backend)
    async with app.run_test(size=(110, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)

        await pilot.press("o")
        await pilot.pause(0.05)

        status = _status(app)
        assert "recipient-only" in status
        assert "original file" in status
        assert "no attachment" not in status
        assert backend.view_once_opens == []


async def test_o_explains_recipient_only_on_an_opened_replay_video() -> None:
    label = "[Replay video sent: opened]"
    backend = _Backend({"t1": [Message(sender="You", text=label, id="m1", from_me=True)]})
    app = _app(backend)
    async with app.run_test(size=(110, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)

        await pilot.press("o")
        await pilot.pause(0.05)

        status = _status(app)
        assert "replay video" in status
        assert "recipient-only" in status
        assert "no attachment" not in status
        assert backend.view_once_opens == []


async def test_f5_explains_recipient_only_on_your_sent_photo() -> None:
    backend = _Backend(
        {
            "t1": [
                Message(sender="Ann", text="hi", id="m0"),
                Message(
                    sender="You",
                    text="[View-once photo sent]",
                    id="m1",
                    from_me=True,
                ),
            ]
        }
    )
    app = _app(backend)
    async with app.run_test(size=(110, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)

        await pilot.press("f5")
        await pilot.pause(0.05)

        status = _status(app)
        assert "recipient-only" in status
        assert "original file" in status
        assert "No attachments" not in status
        # No save dialog: F5 explained instead of asking for a destination.
        assert len(app.screen_stack) == 1


async def test_a_plain_row_still_gets_its_normal_explanation() -> None:
    backend = _Backend({"t1": [Message(sender="Ann", text="hello there", id="m1")]})
    app = _app(backend)
    async with app.run_test(size=(110, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)

        await pilot.press("o")
        await pilot.pause(0.05)

        assert _status(app) == "The selected message has no attachment."
        assert backend.view_once_opens == []


# ----------------------------------------------------------------------
# F6 before anything is staged
# ----------------------------------------------------------------------


async def test_f6_without_staging_points_at_the_pre_send_step() -> None:
    backend = _Backend({"t1": [Message(sender="Ann", text="hi", id="m1")]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _composer(app, pilot, "")

        await pilot.press("f6")
        await pilot.pause(0.05)

        assert (
            _status(app)
            == "F6 changes staged photos/videos before sending. Paste or use F3/F4."
        )
