"""Regression tests for queued composer submissions during slow sends."""

from __future__ import annotations

import asyncio
from pathlib import Path

from textual import events
from textual.widgets import Input, Static

from m_tui.app import MessengerApp
from m_tui.demo import DemoBackend
from m_tui.models import BackendError


class ControlledBackend(DemoBackend):
    """Demo backend whose first outgoing operation can be blocked and fail."""

    def __init__(self, error: Exception | None = None) -> None:
        super().__init__()
        self.error = error
        self.release = asyncio.Event()
        self.release.set()
        self.started = asyncio.Event()
        self.first_done = asyncio.Event()
        self.attempts = 0
        self.send_calls: list[tuple[str, str]] = []
        self.reply_calls: list[tuple[str, str, str]] = []
        self.attachment_calls: list[tuple[str, str]] = []

    async def _gate(self) -> int:
        self.attempts += 1
        attempt = self.attempts
        self.started.set()
        await self.release.wait()
        return attempt

    def _done(self, attempt: int) -> None:
        if attempt == 1:
            self.first_done.set()

    async def send(self, thread_id: str, text: str) -> None:
        self.send_calls.append((thread_id, text))
        attempt = await self._gate()
        try:
            if attempt == 1 and self.error is not None:
                raise self.error
            await super().send(thread_id, text)
        finally:
            self._done(attempt)

    async def reply(self, thread_id: str, message_id: str, text: str) -> None:
        self.reply_calls.append((thread_id, message_id, text))
        attempt = await self._gate()
        try:
            if attempt == 1 and self.error is not None:
                raise self.error
            await super().reply(thread_id, message_id, text)
        finally:
            self._done(attempt)

    async def send_attachment(
        self,
        thread_id: str,
        path: str,
        *,
        image: bool,
        view_once: str = "",
    ) -> None:
        self.attachment_calls.append((thread_id, path))
        attempt = await self._gate()
        try:
            if attempt == 1 and self.error is not None:
                raise self.error
            await super().send_attachment(
                thread_id, path, image=image, view_once=view_once
            )
        finally:
            self._done(attempt)


def make_app(backend: DemoBackend) -> MessengerApp:
    app = MessengerApp(backend, demo=True)
    app.AUTO_REFRESH_SECONDS = 60.0
    return app


async def settle(pilot, count: int = 4) -> None:
    for _ in range(count):
        await pilot.pause()


async def wait_until(pilot, predicate, timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause()
            await asyncio.sleep(0.005)


async def open_alice(app: MessengerApp, pilot) -> None:
    await settle(pilot)
    await app._open_conversation("alice")
    await wait_until(pilot, lambda: app._conversation_state.rendered_thread_id == "alice")
    composer = app.query_one("#composer", Input)
    composer.focus()
    await settle(pilot)


def queue_enter(app: MessengerApp) -> None:
    """Queue a real Textual key event without waiting for its dispatch."""
    app.post_message(events.Key("enter", "\r"))


def status_text(app: MessengerApp) -> str:
    return str(app.query_one("#status", Static).content)


async def finish_first_attempt(backend: ControlledBackend, pilot) -> None:
    backend.release.set()
    await asyncio.wait_for(backend.first_done.wait(), timeout=3.0)
    await pilot.pause(0.2)
    await settle(pilot)


async def test_queued_enter_during_successful_send_is_dropped() -> None:
    backend = ControlledBackend()
    backend.release.clear()
    app = make_app(backend)
    async with app.run_test(size=(110, 36)) as pilot:
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.value = "hello"
        await settle(pilot)

        queue_enter(app)
        await asyncio.wait_for(backend.started.wait(), timeout=3.0)
        assert app._composer_state.sending
        queue_enter(app)
        await asyncio.sleep(0.05)
        await finish_first_attempt(backend, pilot)
        await wait_until(pilot, lambda: not app._composer_state.sending)

        assert backend.send_calls == [("alice", "hello")]
        assert composer.value == ""
        assert app.focused is composer
        assert "Message sent" in status_text(app)


async def test_queued_enter_after_confirmed_failure_does_not_retry() -> None:
    error = BackendError("rejected by server")
    error.response_error = True
    backend = ControlledBackend(error)
    backend.release.clear()
    app = make_app(backend)
    async with app.run_test(size=(110, 36)) as pilot:
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.value = "hello"
        await settle(pilot)

        queue_enter(app)
        await asyncio.wait_for(backend.started.wait(), timeout=3.0)
        queue_enter(app)
        await finish_first_attempt(backend, pilot)

        assert backend.send_calls == [("alice", "hello")]
        assert composer.value == "hello"
        assert "failed" in status_text(app)
        assert "press Enter to retry" in status_text(app)


async def test_unconfirmed_failure_drops_old_enter_but_allows_deliberate_retry() -> None:
    backend = ControlledBackend(BackendError("timed out; delivery is unconfirmed"))
    backend.release.clear()
    app = make_app(backend)
    async with app.run_test(size=(110, 36)) as pilot:
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.value = "hello"
        await settle(pilot)

        queue_enter(app)
        await asyncio.wait_for(backend.started.wait(), timeout=3.0)
        queue_enter(app)
        await finish_first_attempt(backend, pilot)

        assert backend.send_calls == [("alice", "hello")]
        assert composer.value == "hello"
        status = status_text(app)
        assert "unconfirmed" in status
        assert "check" in status.casefold()

        # A new Enter after the failure message is a deliberate retry.
        await pilot.press("enter")
        await wait_until(pilot, lambda: len(backend.send_calls) == 2)
        await wait_until(pilot, lambda: not app._composer_state.sending)
        assert backend.send_calls == [("alice", "hello"), ("alice", "hello")]
        assert composer.value == ""


async def test_reply_route_has_the_same_submission_guard() -> None:
    error = BackendError("reply rejected")
    error.response_error = True
    backend = ControlledBackend(error)
    backend.release.clear()
    app = make_app(backend)
    async with app.run_test(size=(110, 36)) as pilot:
        await open_alice(app, pilot)
        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id is not None)
        await pilot.press("r")
        await wait_until(pilot, lambda: app._composer_state.reply_target is not None)
        target_id = app._composer_state.reply_target[1]
        composer = app.query_one("#composer", Input)
        composer.value = "reply text"
        await settle(pilot)

        queue_enter(app)
        await asyncio.wait_for(backend.started.wait(), timeout=3.0)
        queue_enter(app)
        await finish_first_attempt(backend, pilot)

        assert backend.reply_calls == [("alice", target_id, "reply text")]
        assert composer.value == "reply text"
        assert app._composer_state.reply_target is not None

        await pilot.press("enter")
        await wait_until(pilot, lambda: len(backend.reply_calls) == 2)
        await wait_until(pilot, lambda: not app._composer_state.sending)
        assert app._composer_state.reply_target is None
        assert composer.value == ""


async def test_staged_route_has_the_same_submission_guard(tmp_path: Path) -> None:
    error = BackendError("attachment rejected")
    error.response_error = True
    backend = ControlledBackend(error)
    backend.release.clear()
    app = make_app(backend)
    source = tmp_path / "note.txt"
    source.write_text("attachment", encoding="utf-8")
    async with app.run_test(size=(110, 36)) as pilot:
        await open_alice(app, pilot)
        added, refusals = app._staging.stage_paths("alice", [source])
        assert added and not refusals
        app._sync_staging_strip(preserve_pin=False)
        composer = app.query_one("#composer", Input)
        composer.value = "caption"
        await settle(pilot)

        queue_enter(app)
        await asyncio.wait_for(backend.started.wait(), timeout=3.0)
        queue_enter(app)
        await finish_first_attempt(backend, pilot)

        assert backend.attachment_calls == [("alice", str(source))]
        assert backend.send_calls == []
        assert len(app._staging.items("alice")) == 1
        assert composer.value == "caption"
        assert "failed" in status_text(app)
