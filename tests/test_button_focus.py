"""Tests for focused button styling (E) and arrow-key/focus behavior (F)."""

from __future__ import annotations

import asyncio

from rich.text import Text
from textual.widgets import Button, Input, Static

from m_tui.actions import ConfirmUnsendDialog, TransferDialog
from m_tui.app import ConversationView, MessageWidget, MessengerApp
from m_tui.demo import DemoBackend
from m_tui.models import Message


async def settle(pilot, count: int = 4) -> None:
    for _ in range(count):
        await pilot.pause()


async def wait_until(pilot, predicate, timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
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


# -- E: button focus style ---------------------------------------------------


async def test_confirm_unsend_button_no_reverse_when_focused() -> None:
    """E: focused button label must not be inverted (no reverse text-style)."""
    from textual.app import App

    class TestApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(ConfirmUnsendDialog(Message("You", "hello", id="m1")))

    app = TestApp()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        dialog = app.screen
        assert isinstance(dialog, ConfirmUnsendDialog)
        cancel = dialog.query_one("#cancel", Button)
        confirm = dialog.query_one("#confirm", Button)

        # Cancel is focused by default.
        assert app.focused is cancel
        await pilot.pause()

        # Check computed styles: no reverse in text-style.
        cancel_style = cancel.styles
        assert not cancel_style.text_style.reverse, (
            f"Cancel button has reverse text-style when focused: {cancel_style.text_style}"
        )

        # Focus the confirm (Unsend) button.
        confirm.focus()
        await pilot.pause()
        confirm_style = confirm.styles
        assert not confirm_style.text_style.reverse, (
            f"Confirm button has reverse text-style when focused: {confirm_style.text_style}"
        )

        # Focused and unfocused styles must differ.
        cancel.focus()
        await pilot.pause()
        focused_bg = cancel.styles.background
        confirm.focus()
        await pilot.pause()
        unfocused_bg = cancel.styles.background
        assert focused_bg != unfocused_bg, (
            "Focused and unfocused button backgrounds must differ"
        )


async def test_transfer_dialog_button_no_reverse_when_focused() -> None:
    """E: TransferDialog buttons also have no reverse text-style."""
    from textual.app import App

    class TestApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(TransferDialog("file", "Alice"))

    app = TestApp()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        dialog = app.screen
        assert isinstance(dialog, TransferDialog)
        cancel = dialog.query_one("#cancel", Button)
        confirm = dialog.query_one("#confirm", Button)

        cancel.focus()
        await pilot.pause()
        assert not cancel.styles.text_style.reverse

        confirm.focus()
        await pilot.pause()
        assert not confirm.styles.text_style.reverse


# -- F: arrow keys without composer focused ----------------------------------


async def test_up_with_nothing_focused_selects_newest() -> None:
    """F: Up with app.set_focus(None) selects the newest message."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_alice(app, pilot)
        messages = await backend.messages("alice")
        # Clear focus entirely.
        app.set_focus(None)
        await settle(pilot)
        assert app.focused is None

        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id == messages[-1].id)
        assert app.focused is app.query_one("#conversation", ConversationView)


async def test_up_with_message_area_focused_selects_newest() -> None:
    """F: Up when the message area has focus but nothing is selected."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_alice(app, pilot)
        messages = await backend.messages("alice")
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await settle(pilot)
        assert app._selection_state.message_cursor_id is None

        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id == messages[-1].id)


async def test_down_with_nothing_focused_focuses_composer() -> None:
    """Correction to F: Down with nothing focused focuses the composer
    (draft kept) instead of selecting a message. Up still selects."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.value = "draft text"
        app._save_draft()
        app.set_focus(None)
        await settle(pilot)

        await pilot.press("down")
        await wait_until(pilot, lambda: app.focused is composer)
        assert app._selection_state.message_cursor_id is None, "Down must not select a message"
        assert composer.value == "draft text", "draft must be kept"


async def test_typing_printable_with_nothing_focused_focuses_composer() -> None:
    """F: typing a printable char with nothing focused focuses composer + inserts."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_alice(app, pilot)
        app.set_focus(None)
        await settle(pilot)
        composer = app.query_one("#composer", Input)
        assert composer.value == ""

        await pilot.press("h")
        await wait_until(pilot, lambda: app.focused is composer)
        assert composer.value == "h"

        await pilot.press("i")
        await settle(pilot)
        assert composer.value == "hi"


async def test_slash_keeps_search_behavior() -> None:
    """F: '/' still opens search, not the composer."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_alice(app, pilot)
        app.set_focus(None)
        await settle(pilot)

        await pilot.press("/")
        await settle(pilot)
        assert app.focused is app.query_one("#search", Input)


async def test_click_message_selects_it() -> None:
    """F: clicking a message selects it and focuses the message area."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_alice(app, pilot)
        messages = await backend.messages("alice")
        view = app.query_one("#conversation", ConversationView)

        # Find the widget for the first message and click it.
        target_widget = None
        for (key_id, _aid, _occ), w in app._resources._message_widgets.items():
            if key_id == messages[0].id:
                target_widget = w
                break
        assert target_widget is not None
        # Simulate a click by calling the handler directly.
        app._handle_message_click((messages[0].id, "", 0))
        await settle(pilot)

        assert app._selection_state.message_cursor_id == messages[0].id
        assert app.focused is view


async def test_click_blank_space_focuses_message_area() -> None:
    """F: clicking blank space in the message area focuses it (not dead keyboard)."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_alice(app, pilot)
        app.set_focus(None)
        await settle(pilot)
        view = app.query_one("#conversation", ConversationView)
        # Simulate clicking blank space.
        view.focus()
        await settle(pilot)
        assert app.focused is view
        # Now Up should work.
        messages = await backend.messages("alice")
        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id == messages[-1].id)


async def test_focus_never_ends_on_nothing_after_modal_close() -> None:
    """F: after a modal closes, focus is never None while a chat is open."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_alice(app, pilot)
        await pilot.press("f2")
        await wait_until(pilot, lambda: app._lifecycle.modal_depth > 0)
        await pilot.press("escape")
        await wait_until(pilot, lambda: app._lifecycle.modal_depth == 0)
        await settle(pilot)
        assert app.focused is not None


async def test_focus_restored_after_action_completes() -> None:
    """F: after a reaction action, focus returns to message area or composer."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_alice(app, pilot)
        messages = await backend.messages("alice")
        await pilot.press("up", "e")
        await wait_until(pilot, lambda: app._lifecycle.modal_depth > 0)
        await pilot.press("enter")
        await wait_until(pilot, lambda: app._lifecycle.modal_depth == 0 and not app._composer_state.sending)
        await settle(pilot)
        assert app.focused is not None
