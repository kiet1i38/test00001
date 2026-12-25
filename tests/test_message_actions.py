from __future__ import annotations

import asyncio

from rich.text import Text
from textual.widgets import Button, Input, Static

from m_tui.actions import ConfirmUnsendDialog, EmojiPicker
from m_tui.app import ConversationView, MessageWidget, MessengerApp
from m_tui.demo import DemoBackend


async def settle(pilot, count: int = 4) -> None:
    for _ in range(count):
        await pilot.pause()


async def wait_until(pilot, predicate, timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause()
            await asyncio.sleep(0.005)


async def wait_for_messages(app: MessengerApp, pilot, backend: DemoBackend, predicate):
    async with asyncio.timeout(3.0):
        while True:
            messages = await backend.messages("alice")
            if predicate(messages) and not app._composer_state.sending:
                return messages
            await pilot.pause()
            await asyncio.sleep(0.005)


def make_app(backend: DemoBackend) -> MessengerApp:
    app = MessengerApp(backend, demo=True)
    app.AUTO_REFRESH_SECONDS = 60.0
    return app


async def open_alice(app: MessengerApp, pilot) -> None:
    await settle(pilot)
    await pilot.press("enter")
    await wait_until(pilot, lambda: app._conversation_state.rendered_thread_id == "alice")
    await settle(pilot)


def static_text(app: MessengerApp, selector: str) -> str:
    content = app.query_one(selector, Static).content
    return content.plain if isinstance(content, Text) else str(content)


def log_text(app: MessengerApp) -> str:
    view = app.query_one("#conversation", ConversationView)
    lines: list[str] = []
    for child in view.children:
        if isinstance(child, MessageWidget):
            for sub in child.children:
                if isinstance(sub, Static):
                    content = sub.content
                    lines.append(content.plain if isinstance(content, Text) else str(content))
        elif isinstance(child, Static):
            content = child.content
            lines.append(content.plain if isinstance(content, Text) else str(content))
    return "\n".join(lines)


async def test_selection_navigation_exit_and_composer_letters() -> None:
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_alice(app, pilot)
        messages = await backend.messages("alice")
        composer = app.query_one("#composer", Input)
        composer.value = "draft "
        composer.cursor_position = len(composer.value)
        await settle(pilot)

        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id == messages[-1].id)
        view = app.query_one("#conversation", ConversationView)
        assert app.focused is view
        assert composer.value == "draft "

        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id == messages[-2].id)
        await pilot.press("down")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id == messages[-1].id)
        await pilot.press("enter")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id is None)
        assert app.focused is composer
        assert composer.value == "draft "

        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id is not None)
        await pilot.press("escape")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id is None)
        await pilot.press("r", "u", "e")
        await settle(pilot)
        assert composer.value == "draft rue"
        assert app._composer_state.reply_target is None
        assert app._selection_state.message_cursor_id is None
        assert not isinstance(app.screen, EmojiPicker | ConfirmUnsendDialog)


async def test_down_on_newest_returns_to_composer() -> None:
    """F: Down on the newest message exits selection back to the composer."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_alice(app, pilot)
        messages = await backend.messages("alice")
        composer = app.query_one("#composer", Input)
        composer.value = "keep me"
        await settle(pilot)

        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id == messages[-1].id)
        # Down on the newest message returns to the composer.
        await pilot.press("down")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id is None)
        assert app.focused is composer
        assert composer.value == "keep me"


async def test_reply_cancel_preserves_draft_and_send_keeps_captured_target() -> None:
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.value = "keep draft"
        await settle(pilot)
        await pilot.press("up", "r")
        await wait_until(pilot, lambda: app._composer_state.reply_target is not None)
        assert "Replying to Alice Nguyen: See you at 5 then!" in static_text(app, "#reply-bar")
        await pilot.press("escape")
        await wait_until(pilot, lambda: app._composer_state.reply_target is None)
        assert composer.value == "keep draft"
        assert app._selected_id == "alice"

        original = (await backend.messages("alice"))[-1]
        await pilot.press("up", "r")
        await wait_until(pilot, lambda: app._composer_state.reply_target is not None)
        assert app._composer_state.reply_target[1] == original.id
        composer.value = "reply text"
        await settle(pilot)
        await backend.send("alice", "newer message")
        await app._controllers.refresh._refresh_all(manual=True)
        await settle(pilot)
        assert app._composer_state.reply_target is not None
        assert app._composer_state.reply_target[1] == original.id

        await pilot.press("enter")
        messages = await wait_for_messages(
            app, pilot, backend,
            lambda items: items[-1].text == "reply text" and app._composer_state.reply_target is None,
        )
        assert messages[-1].text == "reply text"
        assert messages[-1].reply_to is not None
        assert messages[-1].reply_to.text == original.text
        assert f"Reply to {original.sender}: {original.text}" in log_text(app)


async def test_reaction_add_change_remove_and_rendering() -> None:
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_alice(app, pilot)
        target_id = (await backend.messages("alice"))[-1].id
        await pilot.press("up", "e")
        await wait_until(pilot, lambda: isinstance(app.screen, EmojiPicker))
        assert not app.screen.allow_remove
        await pilot.press("enter")
        messages = await wait_for_messages(
            app, pilot, backend,
            lambda items: items[-1].reactions and items[-1].reactions[0].emoji == "😀",
        )
        message = messages[-1]
        assert message.id == target_id
        assert [(r.emoji, r.count, r.mine) for r in message.reactions] == [("😀", 1, True)]
        await settle(pilot)
        assert "Reactions:" in log_text(app)
        assert "😀 1 (you)" in log_text(app)

        await pilot.press("e")
        await wait_until(pilot, lambda: isinstance(app.screen, EmojiPicker))
        assert app.screen.allow_remove
        await pilot.press("right", "enter")
        messages = await wait_for_messages(
            app, pilot, backend,
            lambda items: items[-1].reactions and items[-1].reactions[0].emoji == "😃",
        )
        message = messages[-1]
        assert [r.emoji for r in message.reactions] == ["😃"]

        await pilot.press("e")
        await wait_until(pilot, lambda: isinstance(app.screen, EmojiPicker))
        await pilot.press("backspace")
        messages = await wait_for_messages(
            app, pilot, backend, lambda items: not items[-1].reactions
        )
        message = messages[-1]
        assert message.reactions == []
        assert app._selection_state.message_cursor_id == target_id


async def test_unsend_refuses_others_and_confirm_defaults_to_cancel() -> None:
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_alice(app, pilot)
        messages = await backend.messages("alice")
        other_id = messages[-1].id
        own_id = messages[-2].id
        assert messages[-2].from_me
        await pilot.press("up", "u")
        await wait_until(pilot, lambda: "Only your own" in static_text(app, "#status"))
        assert not isinstance(app.screen, ConfirmUnsendDialog)

        await pilot.press("up", "u")
        await wait_until(pilot, lambda: isinstance(app.screen, ConfirmUnsendDialog))
        dialog = app.screen
        assert app.focused is dialog.query_one("#cancel", Button)
        await pilot.press("enter")
        await wait_until(pilot, lambda: not isinstance(app.screen, ConfirmUnsendDialog))
        own = next(m for m in await backend.messages("alice") if m.id == own_id)
        assert not own.unsent

        await pilot.press("u")
        await wait_until(pilot, lambda: isinstance(app.screen, ConfirmUnsendDialog))
        app.screen.query_one("#confirm", Button).focus()
        await pilot.press("enter")
        messages = await wait_for_messages(
            app, pilot, backend,
            lambda items: next(m for m in items if m.id == own_id).unsent,
        )
        own = next(m for m in messages if m.id == own_id)
        other = next(m for m in messages if m.id == other_id)
        assert own.unsent and own.text == ""
        assert not other.unsent
        assert "Message unsent" in log_text(app)


async def test_selection_is_stable_on_refresh_and_never_drifts() -> None:
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_alice(app, pilot)
        messages = await backend.messages("alice")
        selected_id = messages[-2].id
        composer = app.query_one("#composer", Input)
        composer.value = "safe draft"
        await settle(pilot)
        await pilot.press("up", "up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id == selected_id)

        await backend.send("alice", "new latest message")
        await app._controllers.refresh._refresh_all(manual=True)
        await settle(pilot)
        assert app._selection_state.message_cursor_id == selected_id
        assert composer.value == "safe draft"

        backend._threads["alice"].messages[:] = [
            m for m in backend._threads["alice"].messages if m.id != selected_id
        ]
        await app._controllers.refresh._refresh_all(manual=True)
        await settle(pilot)
        assert app._selection_state.message_cursor_id is None
        assert app._selection_state.message_cursor_id != (await backend.messages("alice"))[-1].id
        await wait_until(pilot, lambda: app.focused is composer)
        assert composer.value == "safe draft"
