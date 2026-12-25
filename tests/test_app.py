from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator

import pytest
from rich.text import Text
from textual.widgets import Input, Label, ListView, Static

from m_tui.app import ConversationItem, ConversationView, MessageWidget, MessengerApp
from m_tui.models import Conversation, Message


class FakeBackend:
    def __init__(self) -> None:
        self.conversation_data = [
            Conversation("alpha", "Alpha", "First conversation"),
            Conversation(
                "beta",
                "[red]Beta[/red]",
                "literal [blue]preview[/blue]",
            ),
        ]
        self.message_data = {
            "alpha": [Message("Alice", "alpha message", id="a1")],
            "beta": [Message("Bob", "hello [bold]world[/bold]", id="b1")],
        }
        self.calls: list[str] = []
        self.message_calls: list[str] = []
        self.conversation_calls = 0
        self.start_calls = 0
        self.close_calls = 0
        self.sent: list[tuple[str, str]] = []
        self.active = 0
        self.max_active = 0
        self.fail_send = False
        self.block_next_messages = False
        self.message_started = asyncio.Event()
        self.message_release = asyncio.Event()
        self.send_started = asyncio.Event()
        self.send_release = asyncio.Event()
        self.send_release.set()

    @asynccontextmanager
    async def _tracked(self, name: str) -> AsyncIterator[None]:
        self.calls.append(name)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            yield
        finally:
            self.active -= 1

    async def start(self) -> None:
        async with self._tracked("start"):
            self.start_calls += 1
            await asyncio.sleep(0)

    async def conversations(self) -> list[Conversation]:
        async with self._tracked("conversations"):
            self.conversation_calls += 1
            await asyncio.sleep(0)
            return [
                Conversation(item.id, item.title, item.preview)
                for item in self.conversation_data
            ]

    async def messages(self, thread_id: str) -> list[Message]:
        async with self._tracked("messages"):
            self.message_calls.append(thread_id)
            await asyncio.sleep(0)
            if self.block_next_messages:
                self.block_next_messages = False
                self.message_started.set()
                await self.message_release.wait()
            return list(self.message_data.get(thread_id, []))

    async def send(self, thread_id: str, text: str) -> None:
        async with self._tracked("send"):
            self.send_started.set()
            await self.send_release.wait()
            if self.fail_send:
                raise RuntimeError("offline [red]not markup[/red]")
            self.sent.append((thread_id, text))
            self.message_data.setdefault(thread_id, []).append(
                Message("You", text, id=f"new-{len(self.sent)}")
            )
            for conversation in self.conversation_data:
                if conversation.id == thread_id:
                    conversation.preview = text

    async def close(self) -> None:
        async with self._tracked("close"):
            self.close_calls += 1
            await asyncio.sleep(0)


def make_app(backend: FakeBackend, *, refresh: float = 60.0) -> MessengerApp:
    app = MessengerApp(backend)
    app.AUTO_REFRESH_SECONDS = refresh
    return app


async def settle(pilot, count: int = 3) -> None:
    for _ in range(count):
        await pilot.pause()


async def wait_until(pilot, predicate, timeout: float = 2.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause()
            await asyncio.sleep(0.005)


def static_text(widget: Static | Label) -> str:
    content = widget.content
    return content.plain if isinstance(content, Text) else str(content)


def log_text(app: MessengerApp) -> str:
    """Extract all text from the message widgets in the conversation view."""
    view = app.query_one("#conversation", ConversationView)
    lines: list[str] = []
    for child in view.children:
        if isinstance(child, MessageWidget):
            for sub in child.children:
                if isinstance(sub, Static):
                    content = sub.content
                    if isinstance(content, Text):
                        lines.append(content.plain)
                    else:
                        lines.append(str(content))
        elif isinstance(child, Static):
            content = child.content
            if isinstance(content, Text):
                lines.append(content.plain)
            else:
                lines.append(str(content))
    return "\n".join(lines)


@pytest.mark.asyncio
async def test_explicit_open_search_and_literal_rendering() -> None:
    backend = FakeBackend()
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        assert backend.start_calls == 1
        assert backend.message_calls == []
        assert len(app.query(ConversationItem)) == 2
        assert app.query_one("#composer", Input).disabled

        await pilot.press("/")
        await settle(pilot)
        assert app.focused is app.query_one("#search", Input)
        await pilot.press("r", "e", "d")
        await settle(pilot)
        assert len(app.query(ConversationItem)) == 1
        assert backend.message_calls == []

        item = app.query(ConversationItem).first()
        assert item.title_text == "[red]Beta[/red]"
        assert item.preview_text == "literal [blue]preview[/blue]"
        await pilot.press("enter")
        await settle(pilot)
        assert backend.message_calls == ["beta"]
        assert app._selected_id == "beta"
        assert not app.query_one("#composer", Input).disabled
        assert "hello [bold]world[/bold]" in log_text(app)

    assert backend.close_calls == 1
    assert app.close_error is None


@pytest.mark.asyncio
async def test_failed_send_keeps_draft_and_retry_sends_literally() -> None:
    backend = FakeBackend()
    backend.fail_send = True
    app = make_app(backend)
    draft = "hello [red]literal[/red]"

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot)
        composer = app.query_one("#composer", Input)
        composer.value = draft
        await settle(pilot)
        await pilot.press("enter")
        await wait_until(pilot, lambda: "Draft kept" in static_text(app.query_one("#status", Static)))

        assert backend.sent == []
        assert composer.value == draft
        assert not composer.disabled
        status = static_text(app.query_one("#status", Static))
        assert "offline [red]not markup[/red]" in status
        assert "retry" in status

        backend.fail_send = False
        await pilot.press("enter")
        await wait_until(pilot, lambda: bool(backend.sent) and not composer.disabled)
        await settle(pilot)
        assert backend.sent == [("alpha", draft)]
        assert composer.value == ""
        assert backend.message_data["alpha"][-1] == Message("You", draft, id="new-1")
        assert draft in log_text(app)
        assert backend.max_active == 1


@pytest.mark.asyncio
async def test_refresh_and_escape_preserve_per_conversation_drafts() -> None:
    backend = FakeBackend()
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("ctrl+r")
        await settle(pilot)
        assert backend.conversation_calls >= 2
        assert backend.message_calls == []

        await pilot.press("enter")
        await settle(pilot)
        composer = app.query_one("#composer", Input)
        composer.value = "unsent alpha draft"
        await settle(pilot)
        await pilot.press("ctrl+r")
        await settle(pilot)
        assert composer.value == "unsent alpha draft"
        assert backend.message_calls.count("alpha") >= 2

        await pilot.press("escape")
        await settle(pilot)
        assert app._selected_id is None
        assert composer.disabled
        assert app.focused is app.query_one("#inbox", ListView)

        await pilot.press("enter")
        await settle(pilot)
        assert app._selected_id == "alpha"
        assert composer.value == "unsent alpha draft"


@pytest.mark.asyncio
async def test_automatic_refresh_does_not_open_a_chat() -> None:
    backend = FakeBackend()
    app = make_app(backend, refresh=0.03)

    async with app.run_test(size=(90, 26)) as pilot:
        await settle(pilot)
        await wait_until(pilot, lambda: backend.conversation_calls >= 2)
        assert backend.message_calls == []
        assert app._selected_id is None


@pytest.mark.asyncio
async def test_stale_message_response_cannot_replace_new_chat() -> None:
    backend = FakeBackend()
    backend.block_next_messages = True
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        alpha_task = asyncio.create_task(app._open_conversation("alpha"))
        await asyncio.wait_for(backend.message_started.wait(), timeout=1)
        beta_task = asyncio.create_task(app._open_conversation("beta"))
        await settle(pilot)
        backend.message_release.set()
        await asyncio.wait_for(asyncio.gather(alpha_task, beta_task), timeout=2)
        await settle(pilot)

        assert backend.message_calls == ["alpha", "beta"]
        assert app._selected_id == "beta"
        assert app._rendered_thread_id == "beta"
        assert "hello [bold]world[/bold]" in log_text(app)
        assert "alpha message" not in log_text(app)
        assert backend.max_active == 1


@pytest.mark.asyncio
async def test_send_finishing_after_navigation_does_not_clobber_new_draft() -> None:
    backend = FakeBackend()
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await app._open_conversation("beta")
        composer = app.query_one("#composer", Input)
        composer.value = "beta draft"
        await settle(pilot)
        app.action_back()
        await app._open_conversation("alpha")
        composer.value = "alpha outgoing"
        await settle(pilot)

        backend.send_release.clear()
        send_task = asyncio.create_task(app._send_current())
        await asyncio.wait_for(backend.send_started.wait(), timeout=1)
        beta_task = asyncio.create_task(app._open_conversation("beta"))
        await settle(pilot)
        assert app._selected_id == "beta"
        assert composer.value == "beta draft"
        assert composer.disabled

        backend.send_release.set()
        await asyncio.wait_for(asyncio.gather(send_task, beta_task), timeout=2)
        await settle(pilot)

        assert backend.sent == [("alpha", "alpha outgoing")]
        assert app._selected_id == "beta"
        assert app._rendered_thread_id == "beta"
        assert composer.value == "beta draft"
        assert not composer.disabled
        assert backend.max_active == 1


@pytest.mark.asyncio
async def test_ctrl_q_quits_and_closes_backend() -> None:
    backend = FakeBackend()
    app = make_app(backend)

    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot)
        await pilot.press("ctrl+q")

    assert backend.close_calls == 1
    assert app.close_error is None


@pytest.mark.asyncio
async def test_no_header_and_no_encrypted_labels() -> None:
    """A: header bar and ENCRYPTED labels are removed."""
    backend = FakeBackend()
    backend.conversation_data = [
        Conversation("alpha", "Alpha", "First", encrypted=True),
    ]
    app = make_app(backend, refresh=60.0)
    app.demo = True

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        # No #header element exists.
        assert not app.query("#header")
        assert not app.query("#brand")
        assert not app.query("#header-context")
        # Demo inbox label.
        heading = app.query_one("#inbox-heading", Static)
        assert "INBOX (DEMO)" in static_text(heading)
        # Open the encrypted conversation.
        await pilot.press("enter")
        await settle(pilot)
        # Chat title has no ENCRYPTED.
        chat_title = static_text(app.query_one("#chat-title", Static))
        assert "ENCRYPTED" not in chat_title
        # Inbox rows have no ENCRYPTED.
        for item in app.query(ConversationItem):
            assert "ENCRYPTED" not in item.title_text
            assert "ENCRYPTED" not in item.preview_text
        # Message log has no ENCRYPTED.
        assert "ENCRYPTED" not in log_text(app)


@pytest.mark.asyncio
async def test_return_to_same_chat_discards_first_load_and_late_paste(monkeypatch):
    backend = FakeBackend()
    backend.block_next_messages = True
    app = make_app(backend)
    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        first = asyncio.create_task(app._open_conversation("alpha"))
        await asyncio.wait_for(backend.message_started.wait(), timeout=2)
        token = app._conversation_state.open_token
        clipboard = app._controllers.clipboard
        mark = app._composer_state.last_paste_handled_at
        pasted = []
        monkeypatch.setattr(clipboard, "_start_clipboard_paste", lambda **kw: pasted.append(kw))
        validated = []
        original = app._controllers.composer._validate_reply_target

        def record(thread_id, messages):
            validated.append(thread_id)
            original(thread_id, messages)

        monkeypatch.setattr(app._controllers.composer, "_validate_reply_target", record)
        try:
            second = asyncio.create_task(app._open_conversation("beta"))
            await settle(pilot)
            third = asyncio.create_task(app._open_conversation("alpha"))
            await settle(pilot)
            assert app._selected_id == "alpha"
            clipboard._complete_windows_ctrl_v_fallback("alpha", mark, token)
            assert pasted == []
        finally:
            backend.message_release.set()
        await asyncio.wait_for(asyncio.gather(first, second, third), timeout=4)
        await settle(pilot)
        assert backend.message_calls == ["alpha", "alpha"]
        assert validated == ["alpha", "alpha"]
        assert app._rendered_thread_id == "alpha"
        assert "alpha message" in log_text(app)
        assert app.focused is app.query_one("#composer", Input)
        assert backend.max_active == 1


@pytest.mark.asyncio
async def test_composer_across_responsive_breakpoints():
    app = make_app(FakeBackend())
    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await app._open_conversation("alpha")
        composer = app.query_one("#composer", Input)
        composer.value = "  [green]Việt Nam[/green]  "
        for width in (75, 76, 77):
            for height in (23, 24, 25):
                await pilot.resize_terminal(width, height)
                await settle(pilot)
                assert app.screen.has_class("narrow") == (width < 76)
                assert app.screen.has_class("tight") == (height <= 24)
                assert composer.region.height > 0 and not composer.disabled
                assert composer.value == "  [green]Việt Nam[/green]  "
        await pilot.press("escape")
        assert app._selected_id is None
