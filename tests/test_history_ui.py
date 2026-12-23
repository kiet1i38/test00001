"""Focused tests for older-message loading and the PIN restore flow."""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from rich.text import Text
from textual import events
from textual.widgets import Input, Static

from m_tui.app import ConversationView, MessengerApp
from m_tui.models import (
    Conversation,
    HistoryResult,
    Message,
    RestoreResult,
)
from m_tui.protocol import ProtocolBackend


# -- fake backend -----------------------------------------------------------


class HistoryFakeBackend:
    """Fake backend with programmable history/restore behavior."""

    def __init__(self) -> None:
        self.conversation_data = [
            Conversation("alpha", "Alpha", "First conversation"),
            Conversation("beta", "Beta", "Second conversation"),
            Conversation("empty", "Empty", "No messages"),
            Conversation("enc", "Encrypted", "Needs PIN", encrypted=True),
        ]
        self.message_data: dict[str, list[Message]] = {
            "alpha": [Message("Alice", "alpha msg", id="a1")],
            "beta": [Message("Bob", "beta msg", id="b1")],
            "empty": [],
            "enc": [Message("Eve", "enc msg", id="e1")],
        }
        self.calls: list[str] = []
        self.message_calls: list[str] = []
        self.history_calls: list[str] = []
        self.restore_calls: list[str | None] = []
        self.start_calls = 0
        self.close_calls = 0
        self.active = 0
        self.max_active = 0

        # History behavior control.
        self.history_results: dict[str, list[HistoryResult]] = {}
        self.history_errors: dict[str, list[Exception]] = {}
        self.history_messages: dict[str, list[list[Message]]] = {}
        self.restore_results: list[RestoreResult] = []
        self.restore_errors: list[Exception] = []
        self.block_next_history = False
        self.history_started = asyncio.Event()
        self.history_release = asyncio.Event()
        self.history_release.set()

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
            await asyncio.sleep(0)
            return list(self.conversation_data)

    async def messages(self, thread_id: str) -> list[Message]:
        async with self._tracked("messages"):
            self.message_calls.append(thread_id)
            await asyncio.sleep(0)
            return list(self.message_data.get(thread_id, []))

    async def send(self, thread_id: str, text: str) -> None:
        async with self._tracked("send"):
            await asyncio.sleep(0)

    async def reply(self, thread_id: str, message_id: str, text: str) -> None:
        async with self._tracked("reply"):
            await asyncio.sleep(0)

    async def react(self, thread_id: str, message_id: str, emoji: str) -> None:
        async with self._tracked("react"):
            await asyncio.sleep(0)

    async def unsend(self, thread_id: str, message_id: str) -> None:
        async with self._tracked("unsend"):
            await asyncio.sleep(0)

    async def send_attachment(self, thread_id: str, path: str, *, image: bool) -> None:
        async with self._tracked("attach"):
            await asyncio.sleep(0)

    async def download(self, thread_id: str, attachment_id: str, path: str) -> None:
        async with self._tracked("download"):
            await asyncio.sleep(0)

    async def load_history(self, thread_id: str) -> HistoryResult:
        async with self._tracked("history"):
            self.history_calls.append(thread_id)
            await asyncio.sleep(0)
            if self.block_next_history:
                self.block_next_history = False
                self.history_started.set()
                await self.history_release.wait()
            errors = self.history_errors.get(thread_id)
            if errors:
                raise errors.pop(0)
            results = self.history_results.get(thread_id)
            if results:
                result = results.pop(0)
                # When loaded with added > 0, prepend older messages.
                if result.status == "loaded" and result.added > 0:
                    custom = self.history_messages.get(thread_id)
                    if custom:
                        older = custom.pop(0)
                    else:
                        older = [
                            Message(
                                "Old", f"older-{thread_id}-{i}",
                                id=f"old-{thread_id}-{i}",
                            )
                            for i in range(result.added)
                        ]
                    self.message_data[thread_id] = (
                        older + self.message_data.get(thread_id, [])
                    )
                return result
            return HistoryResult(status="end")

    async def restore_history(self, pin: str | None = None) -> RestoreResult:
        async with self._tracked("restore"):
            self.restore_calls.append(pin)
            await asyncio.sleep(0)
            errors = self.restore_errors
            if errors:
                raise errors.pop(0)
            results = self.restore_results
            if results:
                return results.pop(0)
            return RestoreResult(status="done")

    async def close(self) -> None:
        async with self._tracked("close"):
            self.close_calls += 1
            await asyncio.sleep(0)


def make_app(backend: HistoryFakeBackend, *, refresh: float = 60.0) -> MessengerApp:
    app = MessengerApp(backend)  # type: ignore[arg-type]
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


def static_text(widget: Static) -> str:
    content = widget.content
    return content.plain if isinstance(content, Text) else str(content)


def history_status_text(app: MessengerApp) -> str:
    return static_text(app.query_one("#history-status", Static))


def log_text(app: MessengerApp) -> str:
    view = app.query_one("#conversation", ConversationView)
    lines: list[str] = []
    for child in view.children:
        if isinstance(child, Static):
            content = child.content
            if isinstance(content, Text):
                lines.append(content.plain)
            else:
                lines.append(str(content))
        else:
            for sub in child.children:
                if isinstance(sub, Static):
                    content = sub.content
                    if isinstance(content, Text):
                        lines.append(content.plain)
                    else:
                        lines.append(str(content))
    return "\n".join(lines)


# -- triggers ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_trigger_pageup_at_top_loads_history() -> None:
    backend = HistoryFakeBackend()
    backend.history_results["alpha"] = [
        HistoryResult(status="loaded", added=2),
    ]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot)
        assert app._selected_id == "alpha"
        assert backend.history_calls == []

        # Focus the conversation view and press PageUp at the top.
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)
        await pilot.press("pageup")
        await wait_until(pilot, lambda: len(backend.history_calls) == 1)
        await settle(pilot)
        assert backend.history_calls == ["alpha"]


@pytest.mark.asyncio
async def test_trigger_home_at_top_loads_history() -> None:
    backend = HistoryFakeBackend()
    backend.history_results["alpha"] = [HistoryResult(status="loaded", added=1)]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)
        await pilot.press("home")
        await wait_until(pilot, lambda: len(backend.history_calls) == 1)
        assert backend.history_calls == ["alpha"]


@pytest.mark.asyncio
async def test_trigger_up_at_oldest_message_loads_history() -> None:
    backend = HistoryFakeBackend()
    backend.history_results["alpha"] = [HistoryResult(status="loaded", added=1)]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot)
        # Select the only (oldest) message.
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)
        await pilot.press("up")
        await settle(pilot)
        assert app._message_cursor_id == "a1"
        # Press Up again at the oldest message.
        await pilot.press("up")
        await wait_until(pilot, lambda: len(backend.history_calls) == 1)
        assert backend.history_calls == ["alpha"]


@pytest.mark.asyncio
async def test_trigger_up_in_empty_chat_loads_history() -> None:
    backend = HistoryFakeBackend()
    backend.history_results["empty"] = [HistoryResult(status="loaded", added=2)]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        # Open the empty chat (3rd conversation: alpha, beta, empty, enc).
        await pilot.press("down", "down", "enter")
        await settle(pilot, count=5)
        assert app._selected_id == "empty"
        assert history_status_text(app) == "Scroll up to load messages"

        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)
        await pilot.press("up")
        await wait_until(pilot, lambda: len(backend.history_calls) == 1)
        assert backend.history_calls == ["empty"]


@pytest.mark.asyncio
async def test_no_parallel_requests_per_chat() -> None:
    backend = HistoryFakeBackend()
    backend.block_next_history = True
    backend.history_release.clear()
    backend.history_results["alpha"] = [
        HistoryResult(status="loaded", added=1),
        HistoryResult(status="loaded", added=1),
    ]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)

        # Trigger first load.
        await pilot.press("pageup")
        await asyncio.wait_for(backend.history_started.wait(), timeout=1)

        # Trigger again while loading; should be ignored.
        await pilot.press("pageup")
        await pilot.press("pageup")
        await settle(pilot)
        assert backend.history_calls == ["alpha"]

        # Release and let it finish.
        backend.history_release.set()
        await wait_until(pilot, lambda: "alpha" not in app._history_loading)
        await settle(pilot)

        # Wait out the key throttle, then a new action can trigger another load.
        await asyncio.sleep(0.5)
        await pilot.press("pageup")
        await wait_until(pilot, lambda: len(backend.history_calls) == 2)
        assert backend.history_calls == ["alpha", "alpha"]
        assert backend.max_active == 1


@pytest.mark.asyncio
async def test_end_state_stops_requests() -> None:
    backend = HistoryFakeBackend()
    backend.history_results["alpha"] = [HistoryResult(status="end")]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)

        await pilot.press("pageup")
        await wait_until(pilot, lambda: len(backend.history_calls) == 1)
        await settle(pilot)
        assert history_status_text(app) == "Start of conversation"
        assert "alpha" in app._history_exhausted

        # Further triggers are ignored.
        await pilot.press("pageup")
        await pilot.press("home")
        await settle(pilot)
        assert backend.history_calls == ["alpha"]


@pytest.mark.asyncio
async def test_loaded_with_zero_added_shows_no_new_messages() -> None:
    backend = HistoryFakeBackend()
    backend.history_results["alpha"] = [HistoryResult(status="loaded", added=0)]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)

        await pilot.press("pageup")
        await wait_until(pilot, lambda: len(backend.history_calls) == 1)
        await settle(pilot)
        status = history_status_text(app)
        assert "No new messages yet" in status
        assert "alpha" not in app._history_exhausted


@pytest.mark.asyncio
async def test_error_shows_retry_and_does_not_resend() -> None:
    backend = HistoryFakeBackend()
    backend.history_errors["alpha"] = [RuntimeError("network down")]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)

        await pilot.press("pageup")
        await wait_until(pilot, lambda: len(backend.history_calls) == 1)
        await settle(pilot)
        status = history_status_text(app)
        assert "scroll up to retry" in status

        # Error does not auto-resend; only a new user action retries.
        await settle(pilot, count=5)
        assert backend.history_calls == ["alpha"]

        # Wait out the key throttle, then a new action retries.
        await asyncio.sleep(0.5)
        await pilot.press("pageup")
        await wait_until(pilot, lambda: len(backend.history_calls) == 2)


@pytest.mark.asyncio
async def test_chat_switch_during_loading_ignores_response() -> None:
    backend = HistoryFakeBackend()
    backend.block_next_history = True
    backend.history_release.clear()
    backend.history_results["alpha"] = [HistoryResult(status="loaded", added=5)]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot)
        assert app._selected_id == "alpha"
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)

        # Start loading history for alpha.
        await pilot.press("pageup")
        await asyncio.wait_for(backend.history_started.wait(), timeout=1)

        # Switch to beta while loading (direct call, like other tests do).
        switch_task = asyncio.create_task(app._open_conversation("beta"))
        await settle(pilot)
        assert app._selected_id == "beta"

        # Release the blocked history call.
        backend.history_release.set()
        await asyncio.wait_for(switch_task, timeout=2)
        await settle(pilot, count=5)

        # The late response must not touch beta's UI.
        assert app._selected_id == "beta"
        assert app._rendered_thread_id == "beta"
        assert "beta msg" in log_text(app)
        assert "alpha" not in app._history_loading


@pytest.mark.asyncio
async def test_place_kept_after_prepending() -> None:
    backend = HistoryFakeBackend()
    backend.history_results["alpha"] = [HistoryResult(status="loaded", added=3)]
    backend.history_messages["alpha"] = [[
        Message("Alice", "old1", id="old1"),
        Message("Alice", "old2", id="old2"),
        Message("Alice", "old3", id="old3"),
    ]]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)

        # Select the message so we can verify selection is kept.
        await pilot.press("up")
        await settle(pilot)
        assert app._message_cursor_id == "a1"

        # Trigger history load.
        await pilot.press("up")
        await wait_until(pilot, lambda: len(backend.history_calls) == 1)
        await settle(pilot, count=5)

        # Selection is preserved.
        assert app._message_cursor_id == "a1"
        # Old messages are now present.
        text = log_text(app)
        assert "old1" in text
        assert "alpha msg" in text


# -- PIN dialog -------------------------------------------------------------


@pytest.mark.asyncio
async def test_pin_required_then_done_continues_history() -> None:
    backend = HistoryFakeBackend()
    backend.history_results["enc"] = [
        HistoryResult(status="pin_required"),
        HistoryResult(status="loaded", added=2),
    ]
    backend.restore_results = [RestoreResult(status="done")]
    backend.history_messages["enc"] = [[
        Message("Eve", "older1", id="e0"),
        Message("Eve", "older2", id="e0b"),
    ]]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("down", "down", "down", "enter")
        await settle(pilot)
        assert app._selected_id == "enc"

        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)
        await pilot.press("pageup")
        await wait_until(pilot, lambda: app._modal_depth == 1)

        # PIN dialog should be visible; query within the modal screen.
        dialog = app.screen
        pin_input = dialog.query_one("#pin-input", Input)
        assert pin_input.password

        # Enter wrong-length PIN: should not submit.
        pin_input.value = "123"
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot)
        assert backend.restore_calls == []

        # Enter 6 digits and submit.
        pin_input.value = "123456"
        await settle(pilot)
        await pilot.press("enter")
        await wait_until(pilot, lambda: len(backend.restore_calls) == 1)
        assert backend.restore_calls == ["123456"]

        # Dialog closes and history continues automatically once.
        await wait_until(pilot, lambda: app._modal_depth == 0)
        await wait_until(pilot, lambda: len(backend.history_calls) == 2)
        await settle(pilot, count=5)
        assert backend.history_calls == ["enc", "enc"]
        assert "older1" in log_text(app)


@pytest.mark.asyncio
async def test_wrong_pin_one_call_per_enter() -> None:
    backend = HistoryFakeBackend()
    backend.history_results["enc"] = [HistoryResult(status="pin_required")]
    backend.restore_results = [
        RestoreResult(status="wrong_pin", attempts_remaining=2),
        RestoreResult(status="wrong_pin", attempts_remaining=1),
    ]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("down", "down", "down", "enter")
        await settle(pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)
        await pilot.press("pageup")
        await wait_until(pilot, lambda: app._modal_depth == 1)

        dialog = app.screen
        pin_input = dialog.query_one("#pin-input", Input)

        # First wrong PIN.
        pin_input.value = "111111"
        await settle(pilot)
        await pilot.press("enter")
        await wait_until(pilot, lambda: len(backend.restore_calls) == 1)
        await wait_until(
            pilot,
            lambda: "Wrong PIN" in static_text(dialog.query_one("#pin-error", Static)),
        )
        assert backend.restore_calls == ["111111"]
        # Dialog stays open, field cleared.
        assert app._modal_depth == 1
        assert pin_input.value == ""
        error_text = static_text(dialog.query_one("#pin-error", Static))
        assert "Wrong PIN" in error_text
        assert "2" in error_text

        # Second wrong PIN: exactly one more call.
        pin_input.value = "222222"
        await settle(pilot)
        await pilot.press("enter")
        await wait_until(pilot, lambda: len(backend.restore_calls) == 2)
        await settle(pilot)
        assert backend.restore_calls == ["111111", "222222"]

        # Pressing Enter with empty field does not submit.
        await pilot.press("enter")
        await settle(pilot)
        assert len(backend.restore_calls) == 2


@pytest.mark.asyncio
async def test_locked_disables_input() -> None:
    backend = HistoryFakeBackend()
    backend.history_results["enc"] = [HistoryResult(status="pin_required")]
    backend.restore_results = [
        RestoreResult(status="locked", attempts_remaining=0),
    ]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("down", "down", "down", "enter")
        await settle(pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)
        await pilot.press("pageup")
        await wait_until(pilot, lambda: app._modal_depth == 1)

        dialog = app.screen
        pin_input = dialog.query_one("#pin-input", Input)
        pin_input.value = "999999"
        await settle(pilot)
        await pilot.press("enter")
        await wait_until(pilot, lambda: len(backend.restore_calls) == 1)
        await wait_until(pilot, lambda: pin_input.disabled)

        assert pin_input.disabled
        error_text = static_text(dialog.query_one("#pin-error", Static))
        assert "No attempts left" in error_text
        assert "Messenger" in error_text

        # Enter does nothing when locked.
        await pilot.press("enter")
        await settle(pilot)
        assert len(backend.restore_calls) == 1


@pytest.mark.asyncio
async def test_pin_never_appears_in_status_or_logs() -> None:
    backend = HistoryFakeBackend()
    backend.history_results["enc"] = [HistoryResult(status="pin_required")]
    backend.restore_results = [
        RestoreResult(status="wrong_pin", attempts_remaining=2),
    ]
    app = make_app(backend)
    secret_pin = "954321"

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("down", "down", "down", "enter")
        await settle(pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)
        await pilot.press("pageup")
        await wait_until(pilot, lambda: app._modal_depth == 1)

        dialog = app.screen
        pin_input = dialog.query_one("#pin-input", Input)
        pin_input.value = secret_pin
        await settle(pilot)
        await pilot.press("enter")
        await wait_until(pilot, lambda: len(backend.restore_calls) == 1)
        await wait_until(
            pilot,
            lambda: "Wrong PIN" in static_text(dialog.query_one("#pin-error", Static)),
        )

        # The PIN must not appear anywhere in the UI.
        assert secret_pin not in history_status_text(app)
        assert secret_pin not in static_text(app.query_one("#status", Static))
        assert secret_pin not in static_text(dialog.query_one("#pin-error", Static))
        assert secret_pin not in log_text(app)
        assert secret_pin not in static_text(app.query_one("#shortcuts", Static))
        # The input field is cleared.
        assert pin_input.value == ""


@pytest.mark.asyncio
async def test_restore_error_does_not_resend_pin() -> None:
    backend = HistoryFakeBackend()
    backend.history_results["enc"] = [HistoryResult(status="pin_required")]
    backend.restore_errors = [RuntimeError("connection lost")]
    app = make_app(backend)
    secret_pin = "954321"

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("down", "down", "down", "enter")
        await settle(pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)
        await pilot.press("pageup")
        await wait_until(pilot, lambda: app._modal_depth == 1)

        dialog = app.screen
        pin_input = dialog.query_one("#pin-input", Input)
        pin_input.value = secret_pin
        await settle(pilot)
        await pilot.press("enter")
        await wait_until(pilot, lambda: len(backend.restore_calls) == 1)
        await wait_until(
            pilot,
            lambda: len(static_text(dialog.query_one("#pin-error", Static))) > 0,
        )

        # Exactly one restore call; no automatic retry.
        assert backend.restore_calls == [secret_pin]
        # The PIN does not leak into the error text.
        error_text = static_text(dialog.query_one("#pin-error", Static))
        assert secret_pin not in error_text
        # Field is cleared and re-enabled for the user to decide.
        assert pin_input.value == ""
        assert not pin_input.disabled


@pytest.mark.asyncio
async def test_restore_pending_path() -> None:
    backend = HistoryFakeBackend()
    backend.history_results["enc"] = [
        HistoryResult(status="restore_pending"),
        HistoryResult(status="loaded", added=1),
    ]
    backend.restore_results = [RestoreResult(status="done")]
    backend.history_messages["enc"] = [[
        Message("Eve", "older", id="e0"),
    ]]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("down", "down", "down", "enter")
        await settle(pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)
        await pilot.press("pageup")
        # restore_pending triggers restore without a PIN, then continues.
        await wait_until(pilot, lambda: len(backend.restore_calls) == 1)
        assert backend.restore_calls == [None]
        await wait_until(pilot, lambda: len(backend.history_calls) == 2)
        await settle(pilot, count=5)
        assert backend.history_calls == ["enc", "enc"]
        assert "older" in log_text(app)


@pytest.mark.asyncio
async def test_restore_pending_failure_shows_reason_and_stops() -> None:
    backend = HistoryFakeBackend()
    backend.history_results["enc"] = [
        HistoryResult(status="restore_pending"),
    ]
    backend.restore_results = [
        RestoreResult(status="unavailable", reason="setup failed safely"),
    ]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("down", "down", "down", "enter")
        await settle(pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)
        await pilot.press("pageup")
        await wait_until(pilot, lambda: len(backend.restore_calls) == 1)
        await settle(pilot, count=5)
        # No second history call after failure.
        assert backend.history_calls == ["enc"]
        status = history_status_text(app)
        assert "setup failed safely" in status


@pytest.mark.asyncio
async def test_pin_dialog_escape_cancels() -> None:
    backend = HistoryFakeBackend()
    backend.history_results["enc"] = [HistoryResult(status="pin_required")]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("down", "down", "down", "enter")
        await settle(pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)
        await pilot.press("pageup")
        await wait_until(pilot, lambda: app._modal_depth == 1)

        await pilot.press("escape")
        await wait_until(pilot, lambda: app._modal_depth == 0)
        assert backend.restore_calls == []
        # No automatic history retry after cancel.
        await settle(pilot, count=5)
        assert backend.history_calls == ["enc"]


# -- protocol encoding ------------------------------------------------------


HISTORY_RESTORE_BODY = '''
import json
import sys

LOG = __LOG_PATH__

def out(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    with open(LOG, "a") as fh:
        fh.write(json.dumps(req) + "\\n")
    op = req.get("op")
    if op == "start":
        out({})
    elif op == "history":
        out({"history": {"status": "loaded", "added": 3}})
    elif op == "restore":
        if "pin" in req:
            out({"restore": {"status": "done"}})
        else:
            out({"restore": {"status": "already_done"}})
    else:
        out({"error": "unknown op"})
'''


@pytest.mark.asyncio
async def test_protocol_history_and_restore_encoding(tmp_path: Path) -> None:
    log = tmp_path / "requests.log"
    binary = tmp_path / "m-tui-protocol"
    binary.write_text(
        f"#!{sys.executable}\n"
        + HISTORY_RESTORE_BODY.replace("__LOG_PATH__", json.dumps(str(log)))
    )
    binary.chmod(0o755)

    backend = ProtocolBackend(str(binary))
    await backend.start()

    result = await backend.load_history("thread-1")
    assert result.status == "loaded"
    assert result.added == 3

    restore = await backend.restore_history("123456")
    assert restore.status == "done"

    restore2 = await backend.restore_history()
    assert restore2.status == "already_done"

    await backend.close()

    requests = [
        json.loads(line)
        for line in log.read_text().splitlines()
        if line.strip()
    ]
    assert requests == [
        {"op": "start"},
        {"op": "history", "id": "thread-1"},
        {"op": "restore", "pin": "123456"},
        {"op": "restore"},
    ]


@pytest.mark.asyncio
async def test_protocol_history_timeout_longer_than_default(tmp_path: Path) -> None:
    """history/restore use a timeout longer than the default 90 s."""
    from m_tui.protocol import HISTORY_TIMEOUT, ProtocolBackend

    backend = ProtocolBackend("unused", timeout=1.0)
    assert backend._timeout_for_op("history") >= HISTORY_TIMEOUT
    assert backend._timeout_for_op("restore") >= HISTORY_TIMEOUT
    assert backend._timeout_for_op("messages") == 1.0
    assert backend._timeout_for_op("send") == 1.0


# -- real wheel events --------------------------------------------------------


def wheel(app: MessengerApp, up: bool = True) -> None:
    """Send a real MouseScrollUp/MouseScrollDown event to the conversation view."""
    from m_tui.app import ConversationView

    view = app.query_one("#conversation", ConversationView)
    x, y = view.region.x + 5, view.region.y + 3
    widget, _ = app.screen.get_widget_at(x, y)
    cls = events.MouseScrollUp if up else events.MouseScrollDown
    app.screen._forward_event(
        cls(widget, x, y, 0, -1 if up else 1, 0, False, False, False, x, y)
    )


def message_row(app: MessengerApp, message_id: str) -> int | None:
    """Return the screen row of a message relative to the conversation view."""
    from m_tui.app import ConversationView, MessageWidget

    view = app.query_one("#conversation", ConversationView)
    widgets = [w for w in app.query(MessageWidget) if w.message_id == message_id]
    if not widgets:
        return None
    return widgets[0].region.y - view.region.y


@pytest.mark.asyncio
async def test_wheel_at_top_loads_history() -> None:
    backend = HistoryFakeBackend()
    backend.history_results["alpha"] = [HistoryResult(status="loaded", added=2)]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        view.release_anchor()
        view.scroll_to(y=0, animate=False)
        await settle(pilot)

        wheel(app)
        await wait_until(pilot, lambda: len(backend.history_calls) == 1)
        assert backend.history_calls == ["alpha"]


@pytest.mark.asyncio
async def test_wheel_in_empty_chat_loads_history() -> None:
    backend = HistoryFakeBackend()
    backend.history_results["empty"] = [HistoryResult(status="loaded", added=2)]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("down", "down", "enter")
        await settle(pilot, count=5)
        assert app._selected_id == "empty"
        assert history_status_text(app) == "Scroll up to load messages"

        wheel(app)
        await wait_until(pilot, lambda: len(backend.history_calls) == 1)
        assert backend.history_calls == ["empty"]


@pytest.mark.asyncio
async def test_one_wheel_spin_sends_one_request() -> None:
    """25 wheel events 40ms apart must produce exactly one history request."""
    backend = HistoryFakeBackend()
    backend.history_results["alpha"] = [HistoryResult(status="loaded", added=1)]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        view.release_anchor()
        view.scroll_to(y=0, animate=False)
        await settle(pilot)

        for _ in range(25):
            wheel(app)
            await pilot.pause(0.04)
        await settle(pilot, count=5)
        assert backend.history_calls == ["alpha"]


@pytest.mark.asyncio
async def test_wheel_scroll_speed_unchanged() -> None:
    """Wheel up scrolls the same amount as wheel down when not at top."""
    backend = HistoryFakeBackend()
    backend.message_data["alpha"] = [
        Message("Alice", f"msg {i}", id=f"m{i}") for i in range(50)
    ]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot, count=5)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        view.release_anchor()
        view.scroll_to(y=50, animate=False)
        await settle(pilot)

        y_before = view.scroll_y
        wheel(app, up=True)
        await pilot.pause(0.3)
        up_delta = y_before - view.scroll_y

        y_before = view.scroll_y
        wheel(app, up=False)
        await pilot.pause(0.3)
        down_delta = view.scroll_y - y_before

        assert up_delta > 0
        assert up_delta == down_delta
        # Not at top: no history request.
        assert backend.history_calls == []


@pytest.mark.asyncio
async def test_place_kept_after_wheel_load_and_photos() -> None:
    """After wheel-triggered load, the top message stays at the same row,
    including after photos above it finish loading."""
    backend = HistoryFakeBackend()
    # Messages with images that will load asynchronously.
    backend.message_data["alpha"] = [
        Message("Alice", f"msg {i}", id=f"m{i}",
                attachment_id=f"att{i}" if i % 3 == 0 else "",
                attachment_kind="image" if i % 3 == 0 else "")
        for i in range(20)
    ]
    backend.history_results["alpha"] = [HistoryResult(status="loaded", added=5)]
    backend.history_messages["alpha"] = [[
        Message("Old", f"older {i}", id=f"old{i}",
                attachment_id=f"oldatt{i}" if i % 2 == 0 else "",
                attachment_kind="image" if i % 2 == 0 else "")
        for i in range(5)
    ]]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot, count=5)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        view.release_anchor()
        view.scroll_to(y=0, animate=False)
        await settle(pilot)

        first_id = "m0"
        row_before = message_row(app, first_id)
        assert row_before is not None

        wheel(app)
        await wait_until(pilot, lambda: len(backend.history_calls) == 1)
        await settle(pilot, count=10)

        row_after_load = message_row(app, first_id)
        assert row_after_load == row_before

        # Wait for photos to finish loading.
        await pilot.pause(1.0)
        await settle(pilot, count=10)
        row_after_photos = message_row(app, first_id)
        assert row_after_photos == row_before


@pytest.mark.asyncio
async def test_scrolling_while_loading_not_undone() -> None:
    """If the user scrolls during a history load, the load must not snap back."""
    backend = HistoryFakeBackend()
    backend.block_next_history = True
    backend.history_release.clear()
    backend.message_data["alpha"] = [
        Message("Alice", f"msg {i}", id=f"m{i}") for i in range(50)
    ]
    backend.history_results["alpha"] = [HistoryResult(status="loaded", added=5)]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot, count=5)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        view.release_anchor()
        view.scroll_to(y=0, animate=False)
        await settle(pilot)

        # Start loading.
        wheel(app)
        await asyncio.wait_for(backend.history_started.wait(), timeout=1)

        # User scrolls down while loading.
        view.scroll_to(y=40, animate=False)
        await settle(pilot)
        row_during = message_row(app, "m30")

        # Release the load.
        backend.history_release.set()
        await wait_until(pilot, lambda: "alpha" not in app._history_loading)
        await settle(pilot, count=10)

        # The scroll position must not have been undone.
        row_after = message_row(app, "m30")
        assert row_after == row_during


# -- item 4: placeholder removal -----------------------------------------------


@pytest.mark.asyncio
async def test_placeholder_removed_when_messages_arrive() -> None:
    """'No messages yet. Say hello.' must disappear when messages load."""
    backend = HistoryFakeBackend()
    backend.history_results["empty"] = [HistoryResult(status="loaded", added=2)]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("down", "down", "enter")
        await settle(pilot, count=5)
        assert app._selected_id == "empty"

        view = app.query_one("#conversation", ConversationView)
        # Placeholder is present.
        placeholder_found = any(
            isinstance(child, Static) and "Say hello" in static_text(child)
            for child in view.children
        )
        assert placeholder_found, "Expected placeholder in empty chat"

        # Load messages via wheel.
        wheel(app)
        await wait_until(pilot, lambda: len(backend.history_calls) == 1)
        await settle(pilot, count=10)

        # Placeholder is gone.
        placeholder_found = any(
            isinstance(child, Static) and "Say hello" in static_text(child)
            for child in view.children
        )
        assert not placeholder_found, "Placeholder should be removed after messages arrive"


# -- item 5: _history_loading leak -----------------------------------------------


@pytest.mark.asyncio
async def test_history_loading_flag_cleared_on_error() -> None:
    """_history_loading must not leak when the worker raises."""
    backend = HistoryFakeBackend()
    backend.history_errors["alpha"] = [RuntimeError("boom")]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)

        await pilot.press("pageup")
        await wait_until(pilot, lambda: len(backend.history_calls) == 1)
        await wait_until(pilot, lambda: "alpha" not in app._history_loading)
        assert "alpha" not in app._history_loading


@pytest.mark.asyncio
async def test_history_loading_flag_cleared_on_chat_switch() -> None:
    """Closing/switching chat during load must clear _history_loading."""
    backend = HistoryFakeBackend()
    backend.block_next_history = True
    backend.history_release.clear()
    backend.history_results["alpha"] = [HistoryResult(status="loaded", added=1)]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)

        await pilot.press("pageup")
        await asyncio.wait_for(backend.history_started.wait(), timeout=1)
        assert "alpha" in app._history_loading

        # Switch chat while loading.
        switch_task = asyncio.create_task(app._open_conversation("beta"))
        await settle(pilot)
        backend.history_release.set()
        await asyncio.wait_for(switch_task, timeout=2)
        await settle(pilot, count=5)

        assert "alpha" not in app._history_loading


# -- item 6: empty-field PIN submit -----------------------------------------------


@pytest.mark.asyncio
async def test_empty_pin_submit_ignored() -> None:
    """Enter with an empty PIN field must not submit or clear error text."""
    backend = HistoryFakeBackend()
    backend.history_results["enc"] = [HistoryResult(status="pin_required")]
    backend.restore_results = [
        RestoreResult(status="wrong_pin", attempts_remaining=2),
    ]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await pilot.press("down", "down", "down", "enter")
        await settle(pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)
        await pilot.press("pageup")
        await wait_until(pilot, lambda: app._modal_depth == 1)

        dialog = app.screen
        pin_input = dialog.query_one("#pin-input", Input)

        # Submit a wrong PIN.
        pin_input.value = "111111"
        await settle(pilot)
        await pilot.press("enter")
        await wait_until(pilot, lambda: len(backend.restore_calls) == 1)
        await wait_until(
            pilot,
            lambda: "Wrong PIN" in static_text(dialog.query_one("#pin-error", Static)),
        )
        error_before = static_text(dialog.query_one("#pin-error", Static))
        assert "Wrong PIN" in error_before

        # Field is now empty. Press Enter again — must be ignored.
        assert pin_input.value == ""
        await pilot.press("enter")
        await settle(pilot, count=5)

        # No additional restore call.
        assert len(backend.restore_calls) == 1
        # Error text is unchanged (not replaced with "Enter the 6-digit PIN").
        error_after = static_text(dialog.query_one("#pin-error", Static))
        assert error_after == error_before
        assert "Wrong PIN" in error_after
