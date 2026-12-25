"""UI regressions for bounded message mounting and cached-history growth."""

from __future__ import annotations

import asyncio

import pytest
from textual.widgets import Button

from m_tui.app import ConversationView, MessageWidget, MessengerApp
from m_tui.media_group import compute_media_groups
from m_tui.models import HistoryResult, Message
from test_history_ui import (
    HistoryFakeBackend,
    make_app,
    message_row,
    wheel,
)


async def settle(pilot, count: int = 3) -> None:
    """Drain pending events without repeatedly waiting for global idle."""
    for _ in range(count):
        await pilot.pause(0)


async def wait_until(pilot, predicate, timeout: float = 2.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause(0)
            await asyncio.sleep(0.001)


class WindowBackend(HistoryFakeBackend):
    """Numeric synthetic messages with a controlled number of older pages."""

    def __init__(self, count: int = 180, *, pages: int = 2, page_size: int = 20):
        super().__init__()
        self.oldest = 0
        self.pages_left = pages
        self.page_size = page_size
        self.message_data["alpha"] = [
            Message("Synthetic", f"message {index}", id=str(index))
            for index in range(count)
        ]
        self.replies: list[tuple[str, str, str]] = []
        self.unsends: list[tuple[str, str]] = []

    async def load_history(self, thread_id: str) -> HistoryResult:
        self.history_calls.append(thread_id)
        await asyncio.sleep(0.01)
        if self.block_next_history:
            self.block_next_history = False
            self.history_started.set()
            await self.history_release.wait()
        if not self.pages_left:
            return HistoryResult(status="end")
        new_oldest = self.oldest - self.page_size
        older = [
            Message("Synthetic", f"message {index}", id=str(index))
            for index in range(new_oldest, self.oldest)
        ]
        self.oldest = new_oldest
        self.pages_left -= 1
        self.message_data[thread_id] = older + self.message_data.get(thread_id, [])
        return HistoryResult(status="loaded", added=len(older))

    async def reply(self, thread_id: str, message_id: str, text: str) -> None:
        self.replies.append((thread_id, message_id, text))

    async def unsend(self, thread_id: str, message_id: str) -> None:
        self.unsends.append((thread_id, message_id))


async def open_alpha(app: MessengerApp, pilot, count: int = 180) -> None:
    await settle(pilot)
    await pilot.press("enter")
    await wait_until(
        pilot,
        lambda: app._conversation_state.rendered_thread_id == "alpha"
        and len(app._current_messages) == count,
    )
    await settle(pilot, count=5)


def top_widget(app: MessengerApp) -> MessageWidget | None:
    view = app.query_one("#conversation", ConversationView)
    y = view.scroll_offset.y
    for key in app._history_state.message_window.keys:
        widget = app._resources._message_widgets.get(key)
        if widget is None:
            continue
        region = app._view_region(widget)
        if region.height and region.bottom > y:
            return widget
    return None


def content_top(app: MessengerApp) -> int:
    """Numeric content row at the viewport top, independent of prepends."""
    view = app.query_one("#conversation", ConversationView)
    widget = top_widget(app)
    if widget is None:
        return 0
    region = app._view_region(widget)
    return int(widget.message_id) * 2 - round(region.y - view.scroll_offset.y)


def visible_ids(app: MessengerApp) -> set[int]:
    view = app.query_one("#conversation", ConversationView)
    viewport = view.scrollable_content_region
    return {
        int(widget.message_id)
        for widget in app._resources._message_widgets.values()
        if widget.region.overlaps(viewport)
    }


async def test_open_resize_append_and_return_keep_window_bounded() -> None:
    backend = WindowBackend()
    app = make_app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await open_alpha(app, pilot)
        assert app._history_state.message_window.start == 100
        assert len(app._resources._message_widgets) == 80
        assert backend.history_calls == []

        await pilot.resize_terminal(90, 35)
        await settle(pilot, count=5)
        assert app._history_state.message_window.start == 100
        assert backend.history_calls == []

        backend.message_data["alpha"].append(
            Message("Synthetic", "new message", id="180")
        )
        await app._load_messages("alpha", preserve_scroll=True)
        await settle(pilot, count=5)
        assert app._history_state.message_window.keys[0][0] == "100"
        assert len(app._current_messages) == 181
        assert len(app._resources._message_widgets) == 81
        assert backend.history_calls == []

        await app._open_conversation("beta")
        await app._open_conversation("alpha")
        await wait_until(pilot, lambda: app._conversation_state.rendered_thread_id == "alpha")
        await settle(pilot, count=5)
        assert app._history_state.message_window.start == 101
        assert app.query_one("#conversation", ConversationView).is_pinned
        assert backend.history_calls == []


async def test_cached_growth_finishes_before_any_server_request() -> None:
    backend = WindowBackend(pages=0)
    app = make_app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await open_alpha(app, pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        view.release_anchor()
        view.scroll_to(y=0, animate=False)
        await settle(pilot, count=5)
        assert app._history_state.message_window.start == 100

        previous = app._history_state.message_window.start
        extensions = 0
        for _ in range(1000):
            wheel(app)
            await pilot.pause(0.001)
            current = app._history_state.message_window.start
            if current < previous:
                extensions += 1
                previous = current
                assert backend.history_calls == []
            if current == 0:
                break
        assert previous == 0
        assert extensions >= 3
        assert backend.history_calls == []
        assert len(app._current_messages) == 180


async def test_server_page_arriving_at_top_extends_and_keeps_row() -> None:
    backend = WindowBackend(pages=1)
    backend.block_next_history = True
    backend.history_release.clear()
    app = make_app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await open_alpha(app, pilot)
        app._controllers.messages._render_messages(
            "alpha",
            app._current_messages,
            preserve_scroll=True,
            force=True,
            window_grow=180,
        )
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        view.release_anchor()
        view.scroll_to(y=0, animate=False)
        await settle(pilot, count=5)
        row_before = message_row(app, "0")
        assert row_before is not None

        app._mark_user_scroll_intent()
        app._maybe_load_history_near_top()
        await asyncio.wait_for(backend.history_started.wait(), timeout=2)
        backend.history_release.set()
        await wait_until(pilot, lambda: backend.oldest == -20)
        await wait_until(pilot, lambda: "alpha" not in app._history_state.history_loading)
        await settle(pilot, count=8)
        assert app._history_state.message_window.start == 0
        assert ("-20", "", 0) in app._resources._message_widgets
        assert message_row(app, "0") == row_before


async def test_group_at_window_boundary_is_mounted_as_one_unit() -> None:
    backend = WindowBackend(count=181, pages=0)
    messages = backend.message_data["alpha"]
    for index in range(98, 102):
        messages[index] = Message(
            "Synthetic",
            "Shared a file: synthetic.jpg",
            id="album",
            attachment_id=f"attachment-{index}",
            attachment_kind="image",
            attachment_size=10**12,
            timestamp_ms=index * 1000,
        )
    app = make_app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await open_alpha(app, pilot, count=181)
        assert app._history_state.message_window.start == 98
        album_keys = {("album", f"attachment-{index}", 0) for index in range(98, 102)}
        assert album_keys <= set(app._resources._message_widgets)
        entries = app._compute_widget_keys(app._current_messages)
        units = compute_media_groups(entries)
        album_unit = next(unit for unit in units if 98 in unit)
        assert album_unit == [98, 99, 100, 101]
        assert all(
            app._history_state.message_window.start <= index < app._history_state.message_window.end
            for index in album_unit
        )


async def test_new_message_while_scrolled_up_keeps_reading_row() -> None:
    backend = WindowBackend(pages=0)
    app = make_app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await open_alpha(app, pilot)
        view = app.query_one("#conversation", ConversationView)
        view.release_anchor()
        view.scroll_to(y=100, animate=False)
        await settle(pilot, count=5)
        reference = top_widget(app)
        assert reference is not None
        key = reference.widget_key
        row_before = reference.region.y
        start_before = app._history_state.message_window.keys[0]

        backend.message_data["alpha"].append(
            Message("Synthetic", "new message", id="180")
        )
        await app._load_messages("alpha", preserve_scroll=True)
        await settle(pilot, count=8)
        assert app._history_state.message_window.keys[0] == start_before
        assert app._resources._message_widgets[key].region.y == row_before
        assert ("180", "", 0) in app._resources._message_widgets
        assert backend.history_calls == []


async def test_up_past_first_mounted_extends_then_selects() -> None:
    backend = WindowBackend(pages=0)
    app = make_app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await open_alpha(app, pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        app._handle_message_click(("100", "", 0), 0)
        await settle(pilot, count=3)
        assert app._selection_state.message_cursor_id == "100"

        app._controllers.selection._move_message_selection(-1)
        await settle(pilot, count=5)
        assert app._selection_state.message_cursor_id == "99"
        assert ("99", "", 0) in app._resources._message_widgets
        assert app._history_state.message_window.start == 60
        assert backend.history_calls == []


async def test_idle_bottom_trim_preserves_bottom_and_selection_guard() -> None:
    backend = WindowBackend(pages=0)
    app = make_app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await open_alpha(app, pilot)
        app._controllers.messages._render_messages(
            "alpha",
            app._current_messages,
            preserve_scroll=True,
            force=True,
            window_grow=180,
        )
        view = app.query_one("#conversation", ConversationView)
        view.anchor()
        await settle(pilot, count=8)
        row_before = message_row(app, "179")
        assert row_before is not None
        assert len(app._history_state.message_window.keys) == 180

        app.MESSAGE_WINDOW_IDLE_SECONDS = 0.05
        app.MESSAGE_WINDOW_TRIM_THRESHOLD = 100
        app._history_state.last_user_input_time = 0.0
        app._history_state.user_scroll_intent_at = 0.0
        app._controllers.window_controller._schedule_window_trim("alpha")
        await wait_until(pilot, lambda: len(app._history_state.message_window.keys) <= 80, timeout=3)
        await settle(pilot, count=5)
        assert message_row(app, "179") == row_before
        assert view.scroll_y >= view.max_scroll_y

        app.MESSAGE_WINDOW_IDLE_SECONDS = 60.0
        app._controllers.messages._render_messages(
            "alpha",
            app._current_messages,
            preserve_scroll=True,
            force=True,
            window_grow=180,
        )
        app._select_latest_message()
        app.MESSAGE_WINDOW_IDLE_SECONDS = 0.05
        app.MESSAGE_WINDOW_TRIM_THRESHOLD = 100
        app._history_state.last_user_input_time = 0.0
        app._history_state.user_scroll_intent_at = 0.0
        app._controllers.window_controller._schedule_window_trim("alpha")
        await pilot.pause(0.15)
        assert len(app._history_state.message_window.keys) == 180
        app._controllers.window_controller._cancel_window_trim()


async def test_reply_and_unsend_use_full_list_after_trim() -> None:
    backend = WindowBackend(pages=0)
    backend.message_data["alpha"][0] = Message(
        "You", "own synthetic message", id="0", from_me=True
    )
    app = make_app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await open_alpha(app, pilot)
        assert ("0", "", 0) not in app._resources._message_widgets
        app._selection_state.message_cursor_thread_id = "alpha"
        app._selection_state.message_cursor_id = "0"
        await app._controllers.message_actions._begin_reply()
        assert app._composer_state.reply_target is not None
        assert app._composer_state.reply_target[1] == "0"
        app._controllers.composer._clear_reply_target()

        app._selection_state.message_cursor_thread_id = "alpha"
        app._selection_state.message_cursor_id = "0"
        await app._controllers.message_actions._begin_unsend()
        await wait_until(pilot, lambda: app._lifecycle.modal_depth == 1)
        app.screen.query_one("#confirm", Button).press()
        await wait_until(pilot, lambda: backend.unsends == [("alpha", "0")])
        assert ("0", "", 0) not in app._resources._message_widgets


async def test_history_hold_remounts_its_identity_if_not_mounted() -> None:
    backend = WindowBackend(pages=0)
    app = make_app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await open_alpha(app, pilot)
        assert ("0", "", 0) not in app._resources._message_widgets
        view = app.query_one("#conversation", ConversationView)
        view.release_anchor()
        view.scroll_to(y=0, animate=False)
        await settle(pilot, count=5)
        app._history_state.history_hold["alpha"] = (("0", "", 0), 0)
        app._controllers.history._apply_history_hold("alpha")
        await settle(pilot, count=8)
        assert ("0", "", 0) in app._resources._message_widgets
        assert app._history_state.message_window.start == 0
        assert app._history_state.history_hold.get("alpha") == (("0", "", 0), 0)


async def test_wheel_spin_through_cache_and_two_pages_frame_by_frame() -> None:
    backend = WindowBackend(pages=2, page_size=20)
    app = make_app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await open_alpha(app, pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        view.release_anchor()
        seen = visible_ids(app)
        positions = [content_top(app)]
        top_order = [int(top_widget(app).message_id)]

        for _ in range(1000):
            wheel(app)
            await pilot.pause(0.01)
            positions.append(content_top(app))
            seen |= visible_ids(app)
            widget = top_widget(app)
            if widget is not None:
                message_id = int(widget.message_id)
                if message_id != top_order[-1]:
                    top_order.append(message_id)
            if (
                backend.oldest == -40
                and backend.pages_left == 0
                and app._history_state.message_window.start == 0
                and view.scroll_y <= 0
            ):
                break

        assert backend.oldest == -40
        assert backend.pages_left == 0
        assert len(backend.history_calls) >= 2
        assert seen == set(range(-40, 180))
        assert len(top_order) == len(set(top_order))
        assert all(later < earlier for earlier, later in zip(top_order, top_order[1:]))
        assert top_order[-1] == -40
        steps = [later - earlier for earlier, later in zip(positions, positions[1:])]
        assert max(abs(step) for step in steps) <= 4


async def test_held_up_through_cache_and_two_pages_selects_each_once() -> None:
    backend = WindowBackend(pages=2, page_size=20)
    app = make_app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await open_alpha(app, pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()
        await pilot.press("up")
        await wait_until(pilot, lambda: app._selection_state.message_cursor_id == "179")
        order = [179]

        for _ in range(800):
            previous_request_count = len(backend.history_calls)
            await pilot.press("up")
            await pilot.pause(0.0005)
            if len(backend.history_calls) > previous_request_count:
                assert app._history_state.message_window.start == 0
            cursor = app._selection_state.message_cursor_id
            if cursor is not None and int(cursor) != order[-1]:
                order.append(int(cursor))
            if cursor == "-40" and backend.pages_left == 0:
                break

        assert order == list(range(179, -41, -1))
        assert backend.oldest == -40
        assert backend.pages_left == 0
        assert len(backend.history_calls) >= 2


@pytest.mark.parametrize("key", ["home", "pageup"])
async def test_repeated_top_keys_cross_cache_then_server(key: str) -> None:
    backend = WindowBackend(pages=2, page_size=20)
    app = make_app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await open_alpha(app, pilot)
        view = app.query_one("#conversation", ConversationView)
        view.focus()

        for _ in range(60):
            await pilot.press(key)
            await pilot.pause(0.002)
            if (
                backend.oldest == -40
                and backend.pages_left == 0
                and app._history_state.message_window.start == 0
                and view.scroll_y <= 0
            ):
                break

        assert backend.oldest == -40
        assert backend.pages_left == 0
        assert len(backend.history_calls) >= 2
        assert app._history_state.message_window.start == 0
        assert app._history_state.message_window.keys[0][0] == "-40"
        assert len(app._current_messages) == 220


async def test_open_mounts_plain_window_in_one_batch() -> None:
    backend = WindowBackend(pages=0)
    app = make_app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await settle(pilot)
        view = app.query_one("#conversation", ConversationView)
        original_mount = view.mount
        calls: list[tuple[object, ...]] = []

        def counted_mount(*widgets, **kwargs):
            calls.append(widgets)
            return original_mount(*widgets, **kwargs)

        view.mount = counted_mount
        await open_alpha(app, pilot)
        batched = [widgets for widgets in calls if len(widgets) > 1]
        assert len(batched) == 1
        assert len(batched[0]) == 80
