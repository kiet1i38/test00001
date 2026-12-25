"""The "↓ N new" badge and the tight small-window layout.

The badge stands for messages that arrived while the reader was scrolled
above the newest one.  It never counts history pages, never counts the same
message twice, and disappears as soon as the newest message is on screen.
"""

from __future__ import annotations

import asyncio

import pytest
from rich.text import Text
from textual.widgets import Input, Static

from m_tui.app import (
    ConversationView,
    MessageWidget,
    MessengerApp,
    NewMessagesButton,
    new_messages_label,
)
from m_tui.models import HistoryResult, Message
from test_history_ui import HistoryFakeBackend, make_app, wheel


# -- helpers ----------------------------------------------------------------


def long_chat(count: int = 40) -> HistoryFakeBackend:
    backend = HistoryFakeBackend()
    backend.message_data["alpha"] = [
        Message("Alice", f"message {index}", id=str(index))
        for index in range(count)
    ]
    return backend


async def settle(pilot, count: int = 3) -> None:
    for _ in range(count):
        await pilot.pause(0)


async def wait_until(pilot, predicate, timeout: float = 2.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause(0)
            await asyncio.sleep(0.001)


async def open_alpha(
    app: MessengerApp, pilot, count: int = 40
) -> ConversationView:
    await settle(pilot)
    await pilot.press("enter")
    await wait_until(
        pilot,
        lambda: app._conversation_state.rendered_thread_id == "alpha"
        and len(app._current_messages) == count,
    )
    await settle(pilot, count=5)
    return app.query_one("#conversation", ConversationView)


def badge(app: MessengerApp) -> NewMessagesButton:
    return app.query_one("#new-messages", NewMessagesButton)


def conversation(app: MessengerApp) -> ConversationView:
    return app.query_one("#conversation", ConversationView)


def static_text(widget: Static) -> str:
    content = widget.content
    return content.plain if isinstance(content, Text) else str(content)


async def arrive(
    app: MessengerApp, pilot, backend: HistoryFakeBackend, *texts: str
) -> None:
    """Append messages to the backend and run one background refresh.

    Ids come from the list length, so every batch is unique: reusing one id
    across calls would look like a duplicate arrival and hide a real bug.
    """
    pending = backend.message_data["alpha"]
    base = len(pending)
    pending.extend(
        Message("Alice", text, id=f"late-{base + offset}")
        for offset, text in enumerate(texts)
    )
    await app._controllers.refresh._refresh_all()
    await settle(pilot, count=4)


async def scroll_up(app: MessengerApp, pilot, notches: int = 2) -> None:
    """Wheel up and prove the log really left the bottom."""
    for _ in range(notches):
        wheel(app)
    await settle(pilot, count=4)
    view = conversation(app)
    assert view.scroll_offset.y < view.max_scroll_y, (
        "the wheel did not move the log above the newest row"
    )


async def select_above_bottom(
    app: MessengerApp, pilot, presses: int = 20
) -> None:
    """Walk the message selection up until the log is off the bottom.

    One press only selects the newest row, and the next few stay inside the
    viewport, so the count is driven by the scroll position rather than by a
    guessed number of presses.
    """
    for _ in range(presses):
        await pilot.press("up")
        await settle(pilot, count=2)
        view = conversation(app)
        if view.scroll_offset.y < view.max_scroll_y:
            return
    raise AssertionError("the selection never scrolled above the bottom")


# -- the badge --------------------------------------------------------------


def test_label_caps_and_singular() -> None:
    assert new_messages_label(1) == "↓ 1 new"
    assert new_messages_label(42) == "↓ 42 new"
    assert new_messages_label(120) == "↓ 99+ new"


@pytest.mark.asyncio
async def test_arrival_while_scrolled_up_shows_badge_without_moving_reader() -> None:
    backend = long_chat()
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        view = await open_alpha(app, pilot)
        await scroll_up(app, pilot)
        offset_before = view.scroll_offset.y

        await arrive(app, pilot, backend, "late one")

        strip = badge(app)
        assert app._controllers.new_messages._pending_new_message_count() == 1
        assert strip.count == 1
        assert strip.display is True
        assert static_text(strip) == "↓ 1 new"
        # The reader stays on the row they were reading.
        assert view.scroll_offset.y == offset_before


@pytest.mark.asyncio
async def test_click_jumps_to_newest_and_clears_the_badge() -> None:
    backend = long_chat()
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        view = await open_alpha(app, pilot)
        await scroll_up(app, pilot)
        await arrive(app, pilot, backend, "late one")
        assert badge(app).display is True

        await pilot.click("#new-messages")
        await settle(pilot, count=6)

        assert app._controllers.new_messages._pending_new_message_count() == 0
        assert badge(app).display is False
        assert view.scroll_offset.y >= view.max_scroll_y


@pytest.mark.asyncio
async def test_end_key_jumps_and_ctrl_end_works_without_message_focus() -> None:
    backend = long_chat()
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        view = await open_alpha(app, pilot)
        await scroll_up(app, pilot)
        await arrive(app, pilot, backend, "late one")
        assert app._controllers.new_messages._pending_new_message_count() == 1

        # End in the message log already scrolls down; it also retires
        # the badge so the count cannot outlive the jump.
        view.focus()
        await settle(pilot)
        await pilot.press("end")
        await settle(pilot, count=5)
        assert app._controllers.new_messages._pending_new_message_count() == 0
        assert view.scroll_offset.y >= view.max_scroll_y

        # Ctrl+End reaches the newest message from the composer too.
        await scroll_up(app, pilot)
        await arrive(app, pilot, backend, "late two")
        assert app._controllers.new_messages._pending_new_message_count() == 1
        app.query_one("#composer", Input).focus()
        await settle(pilot)
        await pilot.press("ctrl+end")
        await settle(pilot, count=5)
        assert app._controllers.new_messages._pending_new_message_count() == 0
        assert view.scroll_offset.y >= view.max_scroll_y


@pytest.mark.asyncio
async def test_scrolling_back_to_the_bottom_clears_the_badge() -> None:
    backend = long_chat()
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        view = await open_alpha(app, pilot)
        await scroll_up(app, pilot)
        await arrive(app, pilot, backend, "late one")
        assert app._controllers.new_messages._pending_new_message_count() == 1

        # Wheel down to the newest message instead of jumping.
        for _ in range(40):
            wheel(app, up=False)
        await settle(pilot, count=5)

        assert view.scroll_offset.y >= view.max_scroll_y
        assert app._controllers.new_messages._pending_new_message_count() == 0
        assert badge(app).display is False


@pytest.mark.asyncio
async def test_switching_chats_drops_the_count() -> None:
    backend = long_chat()
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await open_alpha(app, pilot)
        await scroll_up(app, pilot)
        await arrive(app, pilot, backend, "late one")
        assert app._controllers.new_messages._pending_new_message_count() == 1

        # Wide window: Esc leaves the chat from the composer and lands in the
        # inbox, exactly as it does in the narrow one-pane layout.
        assert not app.screen.has_class("narrow")
        await pilot.press("escape")
        await settle(pilot, count=4)

        assert app._selected_id is None
        assert app._conversation_state.new_message_ids == {}
        assert app._controllers.new_messages._pending_new_message_count() == 0
        assert badge(app).display is False


@pytest.mark.asyncio
async def test_counts_are_unique_and_ignore_history_pages_and_own_messages() -> None:
    backend = long_chat()
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await open_alpha(app, pilot)
        await scroll_up(app, pilot)

        await arrive(app, pilot, backend, "late one")
        assert app._controllers.new_messages._pending_new_message_count() == 1

        # A refresh that brings the same message again is not an arrival.
        await app._load_messages("alpha", preserve_scroll=True)
        await settle(pilot, count=3)
        await app._controllers.refresh._refresh_all()
        await settle(pilot, count=3)
        assert app._controllers.new_messages._pending_new_message_count() == 1

        # Two more arrivals count once each.
        await arrive(app, pilot, backend, "late two", "late three")
        assert app._controllers.new_messages._pending_new_message_count() == 3

        # An older page is prepended, exactly as a history load does.
        backend.message_data["alpha"] = [
            Message("Alice", "older 1", id="older-1"),
            Message("Alice", "older 2", id="older-2"),
        ] + backend.message_data["alpha"]
        await app._load_messages("alpha", preserve_scroll=True)
        await settle(pilot, count=3)
        assert app._controllers.new_messages._pending_new_message_count() == 3

        # The reader's own message is not a new arrival for them.
        backend.message_data["alpha"].append(
            Message("Me", "my own", id="own-1", from_me=True)
        )
        await app._load_messages("alpha", preserve_scroll=True)
        await settle(pilot, count=3)
        assert app._controllers.new_messages._pending_new_message_count() == 3


@pytest.mark.asyncio
async def test_no_badge_while_the_newest_message_is_on_screen() -> None:
    backend = long_chat()
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        view = await open_alpha(app, pilot)
        assert view.scroll_offset.y >= view.max_scroll_y

        await arrive(app, pilot, backend, "late one")

        assert app._controllers.new_messages._pending_new_message_count() == 0
        assert badge(app).display is False


@pytest.mark.asyncio
async def test_shortcuts_point_at_end_only_while_the_badge_shows() -> None:
    backend = long_chat()
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        view = await open_alpha(app, pilot)
        view.focus()
        await settle(pilot)
        assert "End ↓" not in static_text(app.query_one("#shortcuts", Static))

        await scroll_up(app, pilot)
        await arrive(app, pilot, backend, "late one")
        view.focus()
        app._update_shortcuts()
        await settle(pilot, count=2)

        # In the message log a bare End is the jump.  The label keeps its
        # space: "↓ 1 new", not "↓1 new".
        shortcuts = static_text(app.query_one("#shortcuts", Static))
        assert "End ↓ 1 new" in shortcuts
        assert "Ctrl+End" not in shortcuts
        # The rest of the hints survive.
        assert "Ctrl+q quit" in shortcuts

        # End moves the text cursor in the composer, so the hint there must
        # name Ctrl+End instead.
        app.query_one("#composer", Input).focus()
        app._update_shortcuts()
        await settle(pilot, count=2)

        composer_hints = static_text(app.query_one("#shortcuts", Static))
        assert "Ctrl+End ↓ 1 new" in composer_hints
        assert "| End ↓ 1 new" not in composer_hints


@pytest.mark.asyncio
async def test_badge_counts_while_an_older_message_is_selected() -> None:
    backend = long_chat(count=60)
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        view = await open_alpha(app, pilot, count=60)
        view.focus()
        await settle(pilot)
        await select_above_bottom(app, pilot)

        newest = app._current_messages[-1].id
        assert app._selection_state.message_cursor_id is not None
        assert app._selection_state.message_cursor_id != newest

        await arrive(app, pilot, backend, "late one")

        # A selection is not a view of the newest row.
        assert app._controllers.new_messages._pending_new_message_count() == 1
        assert badge(app).display is True
        assert app._selection_state.message_cursor_id is not None
        assert app._selection_state.message_cursor_id != newest


@pytest.mark.asyncio
async def test_jump_clears_an_offscreen_selection() -> None:
    backend = long_chat(count=60)
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        view = await open_alpha(app, pilot, count=60)
        view.focus()
        await settle(pilot)
        await select_above_bottom(app, pilot)
        assert app._selection_state.message_cursor_id is not None

        await arrive(app, pilot, backend, "late one")
        assert app._controllers.new_messages._pending_new_message_count() == 1

        await pilot.press("ctrl+end")
        await settle(pilot, count=6)

        assert app._selection_state.message_cursor_id is None
        assert app._controllers.new_messages._pending_new_message_count() == 0
        assert view.scroll_offset.y >= view.max_scroll_y


@pytest.mark.asyncio
async def test_jump_reaches_the_newest_row_in_a_long_chat() -> None:
    backend = long_chat(count=260)
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        view = await open_alpha(app, pilot, count=260)
        await scroll_up(app, pilot, notches=8)
        app._mark_user_scroll_intent()
        # Let the bounded window trim towards the reader while they are far
        # above the newest message.
        app._controllers.messages._render_messages(
            "alpha",
            app._current_messages,
            preserve_scroll=True,
            force=True,
            window_trim=True,
        )
        await settle(pilot, count=4)
        assert view.scroll_offset.y < view.max_scroll_y

        app._jump_to_latest()
        await settle(pilot, count=8)

        entries = app._compute_widget_keys(app._current_messages)
        newest = app._current_messages[-1]
        assert app._history_state.message_window.end == len(entries)
        assert view.scroll_offset.y >= view.max_scroll_y
        assert any(
            widget.message_id == newest.id
            for widget in app.query(MessageWidget)
        )


# -- tight small-window layout ---------------------------------------------


@pytest.mark.asyncio
async def test_small_window_drops_the_wide_chrome_paddings() -> None:
    backend = long_chat(count=6)

    for height, tight in ((30, False), (20, True)):
        app = make_app(backend)
        async with app.run_test(size=(80, height)) as pilot:
            await settle(pilot, count=3)
            await pilot.press("enter")
            await settle(pilot, count=4)

            assert app.screen.has_class("tight") is tight
            title = app.query_one("#chat-title", Static)
            conversation_view = conversation(app)
            composer = app.query_one("#composer", Input)

            assert title.region.height == (1 if tight else 2)
            assert conversation_view.styles.padding.top == (0 if tight else 1)
            assert composer.styles.margin.top == (0 if tight else 1)
            # Tighter chrome never costs the log its rows.
            assert conversation_view.region.height > 0
            # Hints and the badge slot stay put.
            assert "Ctrl+q quit" in static_text(
                app.query_one("#shortcuts", Static)
            )
            assert badge(app).display is False


@pytest.mark.asyncio
async def test_tight_class_follows_a_resize_both_ways() -> None:
    backend = long_chat(count=6)
    app = make_app(backend)

    async with app.run_test(size=(100, 32)) as pilot:
        await settle(pilot, count=3)
        assert not app.screen.has_class("tight")

        await pilot.resize_terminal(80, 20)
        await settle(pilot, count=4)
        assert app.screen.has_class("tight")

        await pilot.resize_terminal(120, 40)
        await settle(pilot, count=4)
        assert not app.screen.has_class("tight")


@pytest.mark.asyncio
async def test_history_load_never_feeds_the_badge() -> None:
    backend = long_chat(count=30)
    backend.history_results["alpha"] = [
        HistoryResult(status="loaded", added=3),
        HistoryResult(status="end"),
    ]
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        view = await open_alpha(app, pilot, count=30)

        view.focus()
        await settle(pilot)
        view.release_anchor()
        view.scroll_to(y=0, animate=False)
        await wait_until(pilot, lambda: view.scroll_offset.y <= 0)
        wheel(app)
        await wait_until(pilot, lambda: len(backend.history_calls) >= 1)
        await settle(pilot, count=4)

        assert app._controllers.new_messages._pending_new_message_count() == 0
        assert badge(app).display is False
