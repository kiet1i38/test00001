"""Tests for focus/selection interactions: clicking composer, tab, shortcuts bar.

Covers Part 1 requirements:
1. Click #composer while a message is selected (draft/scroll/reply preserved).
2. Click #composer while audio/inline video is playing (playback never stopped).
3. Tab to #composer while a message is selected.
4. Focus moving to #inbox and #search updates #shortcuts accurately.
5. Focus returning to #conversation with nothing selected (wide + narrow).
6. Programmatic focus after dialogs, reactions, unsend, and sends.
"""

from __future__ import annotations

import asyncio

from rich.text import Text
from textual.widgets import Input, Static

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


def shortcuts_text(app: MessengerApp) -> str:
    return static_text(app, "#shortcuts")


def find_widget(app: MessengerApp, message_id: str) -> MessageWidget | None:
    """Find the first MessageWidget for a given message id."""
    for (key_id, _aid, _occ), w in app._resources._message_widgets.items():
        if key_id == message_id:
            return w
    return None


async def add_filler_messages(
    backend: DemoBackend, app: MessengerApp, pilot, count: int = 30
) -> None:
    """Add enough messages to make the conversation scrollable."""
    for i in range(count):
        await backend.send("alice", f"filler message {i}")
    await app._controllers.refresh._refresh_all(manual=True)
    await settle(pilot)


class FakeAudioPlayer:
    """Lightweight stand-in for AudioPlayer that records stop() calls.

    Matches the interface used by _update_shortcuts and the escape key
    handler: .stopped, .paused, .matches(), .stop(), .position(), .duration.
    """

    def __init__(
        self,
        thread_id: str,
        message_id: str,
        cache_key: str,
        widget_key: tuple[str, str, int],
    ) -> None:
        self.thread_id = str(thread_id)
        self.message_id = str(message_id)
        self.cache_key = str(cache_key)
        self.widget_key = widget_key
        self.stopped = False
        self.paused = False
        self.stop_called = False
        self.duration = 10.0
        self.label = "Voice message"

    def matches(self, thread_id: str, message_id: str, cache_key: str) -> bool:
        return (
            self.thread_id == str(thread_id)
            and self.message_id == str(message_id)
            and self.cache_key == str(cache_key)
        )

    def stop(self) -> None:
        self.stop_called = True
        self.stopped = True

    def position(self) -> float:
        return 1.0

    def seek_to(self, position: float) -> float:
        return position


# -- 1. Click #composer while a message is selected --------------------------


async def test_click_composer_clears_selection_preserves_everything() -> None:
    """Clicking #composer while a message is selected clears selection cleanly.

    Verifies: focus moves to composer, cursor ids cleared, row repainted,
    shortcuts updated to composer mode, typing inserts text (no actions),
    draft preserved, scroll position preserved, reply target preserved.
    """
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(110, 30)) as pilot:
        await open_alice(app, pilot)
        await add_filler_messages(backend, app, pilot, count=30)
        composer = app.query_one("#composer", Input)
        view = app.query_one("#conversation", ConversationView)

        # Put a draft in the composer.
        composer.value = "draft text "
        composer.cursor_position = len(composer.value)
        await settle(pilot)

        # Select a message via Up.
        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id is not None)
        selected_id = app._selection_state.message_cursor_id
        assert app._selection_state.message_cursor_thread_id == "alice"

        # Verify the MessageWidget has the -selected class.
        widget = find_widget(app, selected_id)
        assert widget is not None, "selected message widget must exist"
        assert widget.has_class("-selected"), "row must have -selected class"

        # Verify #shortcuts shows message selection shortcuts.
        sc = shortcuts_text(app)
        assert "c copy" in sc, f"expected 'c copy' in shortcuts, got: {sc!r}"
        assert "r reply" in sc, f"expected 'r reply' in shortcuts, got: {sc!r}"

        # Set up a reply target (this clears selection and focuses composer).
        await pilot.press("r")
        await wait_until(pilot, lambda: app._composer_state.reply_target is not None)
        assert app._selection_state.message_cursor_id is None, "reply clears selection"

        # Re-select a message while the reply target is active.
        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id is not None)
        selected_id = app._selection_state.message_cursor_id
        widget = find_widget(app, selected_id)
        assert widget is not None
        assert widget.has_class("-selected")

        # Scroll the conversation up to a non-bottom position.
        view.scroll_to(y=0, animate=False, immediate=True)
        await settle(pilot)
        scroll_before = view.scroll_offset.y
        assert scroll_before < view.max_scroll_y, "must not be at bottom"

        # Confirm shortcuts still show message-selection mode.
        sc = shortcuts_text(app)
        assert "c copy" in sc
        assert "r reply" in sc

        # Now click the composer.
        await pilot.click("#composer")
        await wait_until(pilot, lambda: app.focused is composer)
        await settle(pilot)

        # Focus is on composer.
        assert app.focused is composer

        # Cursor ids are cleared.
        assert app._selection_state.message_cursor_id is None
        assert app._selection_state.message_cursor_thread_id is None

        # The previously selected widget no longer has -selected (repainted).
        assert not widget.has_class("-selected"), "row must be repainted"

        # #shortcuts no longer shows message-selection shortcuts.
        sc = shortcuts_text(app)
        assert "c copy" not in sc, f"unexpected 'c copy' in: {sc!r}"
        assert "r reply" not in sc, f"unexpected 'r reply' in: {sc!r}"
        # Should show composer shortcuts (Enter send or Enter send reply).
        assert "Enter send" in sc, f"expected 'Enter send' in: {sc!r}"

        # Typing letters inserts into composer (does not trigger actions).
        composer.cursor_position = len(composer.value)
        await pilot.press("r")
        await pilot.pause()
        await pilot.press("e")
        await pilot.pause()
        await pilot.press("u")
        await settle(pilot)
        # All three characters must be inserted; no action dialog opened.
        assert composer.value.startswith("draft text "), (
            f"draft prefix lost: {composer.value!r}"
        )
        typed = composer.value[len("draft text "):]
        assert sorted(typed) == ["e", "r", "u"], (
            f"expected chars e/r/u inserted, got {typed!r}"
        )
        # No reply/react/unsend dialog should have opened.
        assert not isinstance(app.screen, EmojiPicker | ConfirmUnsendDialog)

        # Draft text is preserved (original prefix + typed chars).
        assert composer.value.startswith("draft text ")

        # Conversation scroll position is preserved.
        assert view.scroll_offset.y == scroll_before, (
            f"scroll changed: {scroll_before} -> {view.scroll_offset.y}"
        )

        # Active _reply_target is preserved.
        assert app._composer_state.reply_target is not None, "reply target must be preserved"


async def test_click_composer_without_reply_target() -> None:
    """Clicking #composer with a selection but no reply target also works."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(110, 30)) as pilot:
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.value = "hello "
        await settle(pilot)

        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id is not None)
        selected_id = app._selection_state.message_cursor_id
        widget = find_widget(app, selected_id)
        assert widget is not None
        assert widget.has_class("-selected")

        await pilot.click("#composer")
        await wait_until(pilot, lambda: app.focused is composer)
        await settle(pilot)

        assert app._selection_state.message_cursor_id is None
        assert app._selection_state.message_cursor_thread_id is None
        assert not widget.has_class("-selected")
        sc = shortcuts_text(app)
        assert "c copy" not in sc
        assert "r reply" not in sc
        assert "Enter send" in sc
        assert composer.value == "hello "
        assert app._composer_state.reply_target is None


# -- 2. Click #composer while audio is playing -------------------------------


async def test_click_composer_while_audio_playing_never_stops() -> None:
    """Clicking #composer while audio plays on a selected message keeps playing.

    Uses a fake player with a stop() spy; asserts stop() was NOT called.
    """
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(110, 30)) as pilot:
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)

        # Select a message.
        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id is not None)
        selected_id = app._selection_state.message_cursor_id
        message = app._controllers.selection._message_for_cursor()
        assert message is not None

        # Install a fake playing audio player matching the selected message.
        cache_key = app._controllers.size_cache._cache_key_for(message)
        fake = FakeAudioPlayer(
            thread_id=app._selected_id or "",
            message_id=str(message.id),
            cache_key=cache_key,
            widget_key=(str(message.id), "", 0),
        )
        app._resources._audio_player = fake
        app._update_shortcuts()
        await settle(pilot)

        # Verify the fake is recognized as playing in shortcuts.
        sc = shortcuts_text(app)
        assert "c copy" in sc  # still in message-selection mode

        widget = find_widget(app, selected_id)
        assert widget is not None
        assert widget.has_class("-selected")

        # Click the composer.
        await pilot.click("#composer")
        await wait_until(pilot, lambda: app.focused is composer)
        await settle(pilot)

        # Selection is cleared.
        assert app._selection_state.message_cursor_id is None
        assert app._selection_state.message_cursor_thread_id is None
        assert not widget.has_class("-selected")

        # Shortcuts updated to composer mode.
        sc = shortcuts_text(app)
        assert "c copy" not in sc
        assert "r reply" not in sc
        assert "Enter send" in sc

        # The audio player was NOT stopped.
        assert not fake.stop_called, "stop() must NOT be called on composer click"
        assert not fake.stopped, "player must still be playing"
        assert app._resources._audio_player is fake, "player reference must be retained"


# -- 3. Tab to #composer while a message is selected -------------------------


async def test_tab_to_composer_clears_selection() -> None:
    """Tabbing from #conversation to #composer clears the selection cleanly."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(110, 30)) as pilot:
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.value = "keep me "
        await settle(pilot)
        view = app.query_one("#conversation", ConversationView)

        # Select a message.
        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id is not None)
        selected_id = app._selection_state.message_cursor_id
        widget = find_widget(app, selected_id)
        assert widget is not None
        assert widget.has_class("-selected")
        assert app.focused is view

        # Verify message-selection shortcuts.
        sc = shortcuts_text(app)
        assert "c copy" in sc
        assert "r reply" in sc

        # Press Tab to move focus to the composer.
        await pilot.press("tab")
        await wait_until(pilot, lambda: app.focused is composer)
        await settle(pilot)

        # Selection is cleared.
        assert app._selection_state.message_cursor_id is None
        assert app._selection_state.message_cursor_thread_id is None
        assert not widget.has_class("-selected")

        # Shortcuts updated to composer mode.
        sc = shortcuts_text(app)
        assert "c copy" not in sc
        assert "r reply" not in sc
        assert "Enter send" in sc

        # Draft preserved.
        assert composer.value == "keep me "


# -- 4. Focus moving to #inbox and #search updates #shortcuts ----------------


async def test_inbox_focus_updates_shortcuts() -> None:
    """Focusing #inbox shows inbox shortcuts, not message/composer shortcuts."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(110, 30)) as pilot:
        await open_alice(app, pilot)

        # Select a message first.
        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id is not None)
        sc = shortcuts_text(app)
        assert "r reply" in sc

        # Move focus to #inbox.
        inbox = app.query_one("#inbox")
        inbox.focus()
        await settle(pilot)
        assert app.focused is inbox

        sc = shortcuts_text(app)
        assert "Enter open" in sc, f"expected 'Enter open' in: {sc!r}"
        assert "/ search" in sc, f"expected '/ search' in: {sc!r}"
        assert "Enter send" not in sc, f"unexpected 'Enter send' in: {sc!r}"
        assert "r reply" not in sc, f"unexpected 'r reply' in: {sc!r}"
        assert "c copy" not in sc, f"unexpected 'c copy' in: {sc!r}"


async def test_search_focus_updates_shortcuts_with_chat_open() -> None:
    """Focusing #search with a chat open shows search shortcuts."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(110, 30)) as pilot:
        await open_alice(app, pilot)

        # Select a message first.
        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id is not None)
        sc = shortcuts_text(app)
        assert "r reply" in sc

        # Move focus to #search via the "/" key.
        await pilot.press("/")
        await wait_until(
            pilot, lambda: app.focused is app.query_one("#search", Input)
        )
        await settle(pilot)

        sc = shortcuts_text(app)
        assert "Enter open match" in sc, f"expected 'Enter open match' in: {sc!r}"
        assert "Enter send" not in sc, f"unexpected 'Enter send' in: {sc!r}"
        assert "r reply" not in sc, f"unexpected 'r reply' in: {sc!r}"
        assert "c copy" not in sc, f"unexpected 'c copy' in: {sc!r}"


async def test_search_focus_no_chat_open() -> None:
    """Focusing #search with no chat open shows 'open a chat first'."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(110, 30)) as pilot:
        await settle(pilot)
        # No chat is open; focus #search directly.
        search = app.query_one("#search", Input)
        search.focus()
        await settle(pilot)
        assert app.focused is search

        sc = shortcuts_text(app)
        assert "Enter open match" in sc, f"expected 'Enter open match' in: {sc!r}"
        assert "open a chat first" in sc, (
            f"expected 'open a chat first' in: {sc!r}"
        )


# -- 5. Focus returning to #conversation with nothing selected ---------------


async def test_conversation_focus_no_selection_wide() -> None:
    """Focusing #conversation with nothing selected shows nav shortcuts (wide)."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(110, 30)) as pilot:
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        view = app.query_one("#conversation", ConversationView)

        # Ensure composer is focused and nothing is selected.
        composer.focus()
        await settle(pilot)
        assert app.focused is composer
        assert app._selection_state.message_cursor_id is None

        # Focus the conversation view (simulates clicking blank space).
        view.focus()
        await settle(pilot)
        assert app.focused is view
        assert app._selection_state.message_cursor_id is None

        sc = shortcuts_text(app)
        assert "Up select message" in sc, (
            f"expected 'Up select message' in: {sc!r}"
        )
        assert "Down composer" in sc, f"expected 'Down composer' in: {sc!r}"
        assert "Enter send" not in sc, f"unexpected 'Enter send' in: {sc!r}"
        assert "r reply" not in sc, f"unexpected 'r reply' in: {sc!r}"
        assert "c copy" not in sc, f"unexpected 'c copy' in: {sc!r}"


async def test_conversation_focus_no_selection_narrow() -> None:
    """Focusing #conversation with nothing selected shows nav shortcuts (narrow)."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(60, 24)) as pilot:
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        view = app.query_one("#conversation", ConversationView)

        # Ensure composer is focused and nothing is selected.
        composer.focus()
        await settle(pilot)
        assert app.focused is composer
        assert app._selection_state.message_cursor_id is None

        # Focus the conversation view.
        view.focus()
        await settle(pilot)
        assert app.focused is view
        assert app._selection_state.message_cursor_id is None

        sc = shortcuts_text(app)
        assert "Up select message" in sc, (
            f"expected 'Up select message' in: {sc!r}"
        )
        assert "Down composer" in sc, f"expected 'Down composer' in: {sc!r}"
        # Narrow terminals include "Esc inbox".
        assert "Esc inbox" in sc, f"expected 'Esc inbox' in: {sc!r}"
        assert "Enter send" not in sc, f"unexpected 'Enter send' in: {sc!r}"
        assert "r reply" not in sc, f"unexpected 'r reply' in: {sc!r}"
        assert "c copy" not in sc, f"unexpected 'c copy' in: {sc!r}"


# -- 6. Programmatic focus after dialogs, reactions, unsend, and sends -------


async def test_reaction_picker_cancel_restores_selection_focus() -> None:
    """Cancelling the reaction picker returns focus to #conversation."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(110, 30)) as pilot:
        await open_alice(app, pilot)
        view = app.query_one("#conversation", ConversationView)

        # Select a message.
        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id is not None)
        selected_id = app._selection_state.message_cursor_id

        # Open the reaction picker and cancel.
        await pilot.press("e")
        await wait_until(pilot, lambda: isinstance(app.screen, EmojiPicker))
        await pilot.press("escape")
        await wait_until(pilot, lambda: not isinstance(app.screen, EmojiPicker))
        await settle(pilot)

        # Focus returns to #conversation, selection preserved.
        assert app.focused is view
        assert app._selection_state.message_cursor_id == selected_id

        # Shortcuts still show message-selection mode.
        sc = shortcuts_text(app)
        assert "c copy" in sc
        assert "r reply" in sc


async def test_reaction_confirm_restores_selection_focus() -> None:
    """Confirming a reaction returns focus to #conversation with selection."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(110, 30)) as pilot:
        await open_alice(app, pilot)
        view = app.query_one("#conversation", ConversationView)

        # Select a message.
        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id is not None)
        selected_id = app._selection_state.message_cursor_id

        # Open the reaction picker and confirm (enter selects first emoji).
        await pilot.press("e")
        await wait_until(pilot, lambda: isinstance(app.screen, EmojiPicker))
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: not isinstance(app.screen, EmojiPicker) and not app._composer_state.sending,
        )
        await settle(pilot)

        # Focus returns to #conversation, selection preserved.
        assert app.focused is view
        assert app._selection_state.message_cursor_id == selected_id

        # Shortcuts still show message-selection mode.
        sc = shortcuts_text(app)
        assert "c copy" in sc
        assert "r reply" in sc


async def test_unsend_dialog_cancel_restores_selection_focus() -> None:
    """Cancelling the unsend dialog returns focus to #conversation."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(110, 30)) as pilot:
        await open_alice(app, pilot)
        view = app.query_one("#conversation", ConversationView)
        messages = await backend.messages("alice")

        # Select an own message (messages[-2] is from "You").
        own_id = messages[-2].id
        assert messages[-2].from_me, "test requires an own message"
        await pilot.press("up", "up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id == own_id)

        # Open the unsend dialog and cancel.
        await pilot.press("u")
        await wait_until(
            pilot, lambda: isinstance(app.screen, ConfirmUnsendDialog)
        )
        await pilot.press("escape")
        await wait_until(
            pilot, lambda: not isinstance(app.screen, ConfirmUnsendDialog)
        )
        await settle(pilot)

        # Focus returns to #conversation, selection preserved.
        assert app.focused is view
        assert app._selection_state.message_cursor_id == own_id

        # Shortcuts still show message-selection mode.
        sc = shortcuts_text(app)
        assert "c copy" in sc
        assert "r reply" in sc


async def test_emoji_picker_from_composer_cancel_restores_composer() -> None:
    """F2 emoji picker cancelled from composer returns focus to composer."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(110, 30)) as pilot:
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.value = "draft "
        composer.cursor_position = len(composer.value)
        await settle(pilot)

        # Ensure composer is focused, nothing selected.
        composer.focus()
        await settle(pilot)
        assert app.focused is composer
        assert app._selection_state.message_cursor_id is None

        # Open F2 emoji picker and cancel.
        await pilot.press("f2")
        await wait_until(pilot, lambda: isinstance(app.screen, EmojiPicker))
        await pilot.press("escape")
        await wait_until(pilot, lambda: not isinstance(app.screen, EmojiPicker))
        await settle(pilot)

        # Focus returns to composer.
        assert app.focused is composer
        assert app._selection_state.message_cursor_id is None

        # Shortcuts show composer mode.
        sc = shortcuts_text(app)
        assert "Enter send" in sc
        assert "c copy" not in sc
        assert "r reply" not in sc

        # Draft preserved.
        assert composer.value == "draft "


async def test_emoji_picker_from_composer_insert_restores_composer() -> None:
    """F2 emoji picker insert from composer returns focus to composer."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(110, 30)) as pilot:
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.value = "draft "
        composer.cursor_position = len(composer.value)
        await settle(pilot)

        composer.focus()
        await settle(pilot)
        assert app.focused is composer

        # Open F2 emoji picker and insert (enter selects first emoji).
        await pilot.press("f2")
        await wait_until(pilot, lambda: isinstance(app.screen, EmojiPicker))
        await pilot.press("enter")
        await wait_until(pilot, lambda: not isinstance(app.screen, EmojiPicker))
        await settle(pilot)

        # Focus returns to composer.
        assert app.focused is composer
        assert app._selection_state.message_cursor_id is None

        # Shortcuts show composer mode.
        sc = shortcuts_text(app)
        assert "Enter send" in sc
        assert "c copy" not in sc

        # An emoji was inserted into the draft.
        assert len(composer.value) > len("draft ")
        assert composer.value.startswith("draft ")


async def test_emoji_picker_with_selection_cancel_updates_shortcuts() -> None:
    """F2 cancel while a message is selected: shortcuts match focused composer.

    _restore_composer_focus programmatically focuses #composer. Programmatic
    focus preserves the selection, but #shortcuts always reflects the focused
    widget, so it shows composer shortcuts. The draft must survive untouched.
    """
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(110, 30)) as pilot:
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.value = "draft "
        composer.cursor_position = len(composer.value)
        await settle(pilot)

        # Select a message.
        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id is not None)
        selected_id = app._selection_state.message_cursor_id
        widget = find_widget(app, selected_id)
        assert widget is not None
        assert widget.has_class("-selected")

        # Open F2 emoji picker and cancel.
        await pilot.press("f2")
        await wait_until(pilot, lambda: isinstance(app.screen, EmojiPicker))
        await pilot.press("escape")
        await wait_until(pilot, lambda: not isinstance(app.screen, EmojiPicker))
        await settle(pilot)

        # _restore_composer_focus programmatically focused the composer.
        assert app.focused is composer

        # Shortcuts match the focused composer (not the preserved selection).
        sc = shortcuts_text(app)
        assert "Enter send" in sc, f"expected 'Enter send' in: {sc!r}"
        assert "c copy" not in sc, f"unexpected 'c copy' in: {sc!r}"
        assert "r reply" not in sc, f"unexpected 'r reply' in: {sc!r}"

        # Programmatic focus did not crash or lose the draft.
        assert composer.value == "draft ", f"draft lost: {composer.value!r}"


async def test_programmatic_composer_focus_preserves_selection_and_updates_shortcuts() -> None:
    """Programmatic composer.focus() keeps selection; shortcuts follow focus.

    Programmatic focus must not clear _message_cursor_id (existing tests in
    test_inline_video.py / test_media_group.py rely on this), but #shortcuts
    always mirrors the focused widget. A real user click still clears.
    """
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(110, 30)) as pilot:
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)

        # Select a message.
        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id is not None)
        selected_id = app._selection_state.message_cursor_id
        widget = find_widget(app, selected_id)
        assert widget is not None
        assert widget.has_class("-selected")

        # Programmatic focus: selection preserved, shortcuts follow focus.
        composer.focus()
        await settle(pilot)

        assert app.focused is composer
        assert app._selection_state.message_cursor_id == selected_id, (
            "programmatic focus must preserve selection"
        )
        assert widget.has_class("-selected"), "row must keep -selected"

        sc = shortcuts_text(app)
        assert "Enter send" in sc, f"expected 'Enter send' in: {sc!r}"
        assert "c copy" not in sc, f"unexpected 'c copy' in: {sc!r}"
        assert "r reply" not in sc, f"unexpected 'r reply' in: {sc!r}"

        # A real user click on #composer clears the selection.
        await pilot.click("#composer")
        await settle(pilot)

        assert app.focused is composer
        assert app._selection_state.message_cursor_id is None, "click must clear selection"
        assert not widget.has_class("-selected"), "row must be repainted"


async def test_send_message_restores_composer_focus() -> None:
    """Sending a text message returns focus to the composer."""
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(110, 30)) as pilot:
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)

        # Focus composer and type a message.
        composer.focus()
        await settle(pilot)
        composer.value = "test message"
        composer.cursor_position = len(composer.value)
        await settle(pilot)

        # Send with Enter.
        await pilot.press("enter")
        await wait_until(pilot, lambda: not app._composer_state.sending)
        await settle(pilot)

        # Focus returns to composer.
        assert app.focused is composer
        assert app._selection_state.message_cursor_id is None

        # Shortcuts show composer mode.
        sc = shortcuts_text(app)
        assert "Enter send" in sc
        assert "c copy" not in sc
        assert "r reply" not in sc

        # Composer is cleared after successful send.
        assert composer.value == ""
