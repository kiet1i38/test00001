"""Regression tests for in-place inbox reconciliation and cheap rows."""

from __future__ import annotations

import random

from textual.containers import Vertical
from textual.screen import Screen
from textual.widget import Widget
from textual.widgets import Input, ListView, Static

from m_tui.app import (
    ConversationItem,
    InboxListView,
    MessageWidget,
    MessengerApp,
)
from m_tui.models import Conversation, Message
from test_app import FakeBackend, make_app, wait_until


def make_inbox(count: int = 8, message_count: int = 2):
    backend = FakeBackend()
    backend.conversation_data = [
        Conversation(f"c{index:02d}", f"Title {index:02d}", f"Preview {index:02d}")
        for index in range(count)
    ]
    backend.message_data = {
        conversation.id: [
            Message("sender", f"message {position}", id=f"m-{conversation.id}-{position}")
            for position in range(message_count)
        ]
        for conversation in backend.conversation_data
    }
    return backend, make_app(backend)


def row_ids(app: MessengerApp) -> list[str]:
    return [item.conversation_id for item in app.query(ConversationItem)]


def row_values(app: MessengerApp) -> list[tuple[str, str, str]]:
    return [
        (item.conversation_id, item.title_text, item.preview_text)
        for item in app.query(ConversationItem)
    ]


def assert_highlight(app: MessengerApp, conversation_id: str | None) -> None:
    rows = list(app.query(ConversationItem))
    inbox = app.query_one("#inbox", InboxListView)
    expected = [] if conversation_id is None else [conversation_id]
    assert [item.conversation_id for item in rows if item.highlighted] == expected
    assert [item.conversation_id for item in rows if item.has_class("-highlight")] == expected
    assert app._conversation_state.highlighted_id == conversation_id
    assert list(inbox._nodes) == rows
    if conversation_id is None:
        assert inbox.index is None
    else:
        assert inbox.index == row_ids(app).index(conversation_id)
        assert rows[inbox.index].conversation_id == conversation_id


async def apply_conversations(
    app: MessengerApp, pilot, conversations: list[Conversation]
) -> None:
    app._conversation_state.conversations = list(conversations)
    expected = [
        (conversation.id, conversation.title, conversation.preview)
        for conversation in conversations
    ]
    await app._rebuild_inbox()
    await wait_until(
        pilot,
        lambda: [
            (item.conversation_id, item.title_text, item.preview_text)
            for item in app.query(ConversationItem)
        ]
        == expected,
    )


async def open_first(app: MessengerApp, pilot) -> None:
    await app._open_conversation("c00")
    await wait_until(pilot, lambda: app._conversation_state.rendered_thread_id == "c00")
    await wait_until(pilot, lambda: not app._conversation_state.loading_messages)


async def wait_for_idle(app: MessengerApp, pilot) -> None:
    await pilot.pause()
    await wait_until(
        pilot,
        lambda: not app.screen._layout_required
        and not app.screen._scroll_required
        and app._media_cull_timer is None
        and app._media_cull_max_timer is None,
    )


async def test_row_identity_survives_text_changes_moves_inserts_and_removals() -> None:
    backend, app = make_inbox(7)
    async with app.run_test(size=(100, 30)) as pilot:
        await wait_until(pilot, lambda: len(app.query(ConversationItem)) == 7)
        original = {item.conversation_id: item for item in app.query(ConversationItem)}
        changed = Conversation("c05", "Changed title", "Changed preview")
        inserted = Conversation("new", "Inserted", "Inserted preview")
        desired = [changed, backend.conversation_data[0], inserted, backend.conversation_data[2], backend.conversation_data[6]]

        await apply_conversations(app, pilot, desired)

        rows = list(app.query(ConversationItem))
        assert row_ids(app) == ["c05", "c00", "new", "c02", "c06"]
        assert rows[0] is original["c05"]
        assert rows[1] is original["c00"]
        assert rows[3] is original["c02"]
        assert rows[4] is original["c06"]
        assert "new" not in original
        assert rows[0].title_text == "Changed title"
        assert rows[0].preview_text == "Changed preview"
        assert all(not list(item.children) for item in rows)
        assert_highlight(app, "c00")


async def test_highlight_follows_conversation_through_updates_and_search() -> None:
    backend, app = make_inbox(7)
    async with app.run_test(size=(100, 30)) as pilot:
        await wait_until(pilot, lambda: len(app.query(ConversationItem)) == 7)
        inbox = app.query_one("#inbox", InboxListView)
        inbox.index = 2
        await wait_until(pilot, lambda: app._conversation_state.highlighted_id == "c02")

        moved = backend.conversation_data[4]
        desired = [moved, *backend.conversation_data[:4], *backend.conversation_data[5:]]
        await apply_conversations(app, pilot, desired)
        assert_highlight(app, "c02")

        inserted = Conversation("new", "Inserted", "Inserted preview")
        desired = [desired[0], inserted, *desired[1:]]
        await apply_conversations(app, pilot, desired)
        assert_highlight(app, "c02")

        desired = [item for item in desired if item.id != "c00"]
        await apply_conversations(app, pilot, desired)
        assert_highlight(app, "c02")

        desired = [item for item in desired if item.id != "c02"]
        await apply_conversations(app, pilot, desired)
        assert_highlight(app, desired[0].id)

        search = app.query_one("#search", Input)
        search.value = "c04"
        await wait_until(pilot, lambda: row_ids(app) == ["c04"])
        assert_highlight(app, "c04")
        search.value = ""
        await wait_until(pilot, lambda: len(app.query(ConversationItem)) == len(desired))
        assert_highlight(app, "c04")
        assert app._selected_id is None
        assert backend.message_calls == []


async def test_updates_emit_no_highlight_or_selected_events(monkeypatch) -> None:
    backend, app = make_inbox(6)
    events: list[tuple[str, str | None]] = []
    original_highlighted = MessengerApp.on_list_view_highlighted
    original_selected = MessengerApp.on_list_view_selected

    def record_highlighted(self, event) -> None:
        events.append(("highlighted", getattr(event.item, "conversation_id", None)))
        original_highlighted(self, event)

    async def record_selected(self, event) -> None:
        events.append(("selected", getattr(event.item, "conversation_id", None)))
        await original_selected(self, event)

    monkeypatch.setattr(MessengerApp, "on_list_view_highlighted", record_highlighted)
    monkeypatch.setattr(MessengerApp, "on_list_view_selected", record_selected)

    async with app.run_test(size=(100, 30)) as pilot:
        await wait_until(pilot, lambda: len(app.query(ConversationItem)) == 6)
        events.clear()
        desired = [backend.conversation_data[4], backend.conversation_data[0], backend.conversation_data[2]]
        await apply_conversations(app, pilot, desired)
        await pilot.pause()
        assert events == []
        assert app._selected_id is None
        assert backend.message_calls == []


async def test_enter_and_mouse_after_reorder_open_the_highlighted_conversation() -> None:
    backend, app = make_inbox(5)
    async with app.run_test(size=(100, 30)) as pilot:
        await wait_until(pilot, lambda: len(app.query(ConversationItem)) == 5)
        inbox = app.query_one("#inbox", InboxListView)
        inbox.index = 1
        await wait_until(pilot, lambda: app._conversation_state.highlighted_id == "c01")
        desired = [backend.conversation_data[3], *backend.conversation_data[:3], backend.conversation_data[4]]
        await apply_conversations(app, pilot, desired)
        assert_highlight(app, "c01")

        await pilot.press("enter")
        await wait_until(pilot, lambda: app._selected_id == "c01")
        assert backend.message_calls[-1] == "c01"

        app.action_back()
        await wait_until(pilot, lambda: app._selected_id is None)
        desired = [backend.conversation_data[2], *[item for item in desired if item.id != "c02"]]
        await apply_conversations(app, pilot, desired)
        rows = list(app.query(ConversationItem))
        await wait_until(
            pilot,
            lambda: all(
                rows[index].region.y < rows[index + 1].region.y
                for index in range(len(rows) - 1)
            ),
        )
        target = next(item for item in app.query(ConversationItem) if item.conversation_id == "c03")
        await pilot.click(target, offset=(2, 1))
        await wait_until(pilot, lambda: app._selected_id == "c03")
        assert backend.message_calls[-1] == "c03"


async def test_scroll_anchor_survives_text_updates_and_move_to_top() -> None:
    backend, app = make_inbox(40)
    async with app.run_test(size=(80, 20)) as pilot:
        await wait_until(pilot, lambda: len(app.query(ConversationItem)) == 40)
        inbox = app.query_one("#inbox", InboxListView)
        await wait_until(pilot, lambda: inbox.max_scroll_y > 0)
        target_y = min(12, inbox.max_scroll_y)
        inbox.scroll_to(y=target_y, animate=False, immediate=True)
        await wait_until(pilot, lambda: inbox.scroll_offset.y == target_y)
        before_offset = inbox.scroll_offset

        def anchor() -> tuple[str, int]:
            scroll_y = inbox.scroll_offset.y
            for item in inbox.children:
                if isinstance(item, ConversationItem) and item.virtual_region.bottom > scroll_y:
                    return item.conversation_id, item.virtual_region.y - scroll_y
            raise AssertionError("no visible inbox row")

        anchor_id, anchor_offset = anchor()
        changed = Conversation("c39", "Title 39", "changed below")
        desired = [*backend.conversation_data[:39], changed]
        await apply_conversations(app, pilot, desired)
        assert inbox.scroll_offset == before_offset
        assert anchor() == (anchor_id, anchor_offset)

        moved = desired[-1]
        desired = [moved, *desired[:-1]]
        await apply_conversations(app, pilot, desired)
        await wait_until(
            pilot,
            lambda: abs(anchor()[1] - anchor_offset) <= 1,
        )
        assert anchor()[0] == anchor_id
        assert inbox.scroll_offset.y > 0


async def test_unchanged_poll_has_no_layout_or_static_updates(monkeypatch) -> None:
    backend, app = make_inbox(5, message_count=3)
    async with app.run_test(size=(100, 30)) as pilot:
        await wait_until(pilot, lambda: len(app.query(ConversationItem)) == 5)
        await open_first(app, pilot)
        await wait_for_idle(app, pilot)
        layouts: list[object] = []
        updates: list[object] = []
        original_layout = Screen._refresh_layout
        original_update = Static.update

        def count_layout(screen, *args, **kwargs):
            layouts.append(screen)
            return original_layout(screen, *args, **kwargs)

        def count_update(widget, *args, **kwargs):
            updates.append(widget)
            return original_update(widget, *args, **kwargs)

        monkeypatch.setattr(Screen, "_refresh_layout", count_layout)
        monkeypatch.setattr(Static, "update", count_update)
        conversation_calls = backend.conversation_calls
        message_calls = len(backend.message_calls)

        await app._controllers.refresh._refresh_all()
        await wait_until(
            pilot,
            lambda: backend.conversation_calls == conversation_calls + 1
            and len(backend.message_calls) == message_calls + 1,
        )
        await pilot.pause()
        assert layouts == []
        assert updates == []


async def test_inbox_reorder_does_not_layout_or_restyle_message_widgets(monkeypatch) -> None:
    backend, app = make_inbox(8, message_count=4)
    async with app.run_test(size=(100, 30)) as pilot:
        await wait_until(pilot, lambda: len(app.query(ConversationItem)) == 8)
        await open_first(app, pilot)
        await wait_for_idle(app, pilot)
        original_widgets = dict(app._resources._message_widgets)
        layouts: list[object] = []
        style_updates: list[object] = []
        original_size_updated = Vertical._size_updated
        original_update_styles = Widget.update_node_styles

        def count_size(widget, *args, **kwargs):
            if isinstance(widget, MessageWidget):
                layouts.append(widget)
            return original_size_updated(widget, *args, **kwargs)

        def count_styles(widget, *args, **kwargs):
            if isinstance(widget, MessageWidget):
                style_updates.append(widget)
            return original_update_styles(widget, *args, **kwargs)

        monkeypatch.setattr(Vertical, "_size_updated", count_size)
        monkeypatch.setattr(Widget, "update_node_styles", count_styles)
        desired = [backend.conversation_data[6], *backend.conversation_data[:6], backend.conversation_data[7]]
        await apply_conversations(app, pilot, desired)
        await pilot.pause()

        assert layouts == []
        assert style_updates == []
        assert app._resources._message_widgets == original_widgets


async def test_plain_append_mounts_only_the_new_message_widget(monkeypatch) -> None:
    backend, app = make_inbox(3, message_count=3)
    async with app.run_test(size=(100, 30)) as pilot:
        await wait_until(pilot, lambda: len(app.query(ConversationItem)) == 3)
        await open_first(app, pilot)
        await wait_for_idle(app, pilot)
        original_widgets = dict(app._resources._message_widgets)
        updates: list[object] = []
        original_update = MessageWidget.update

        def count_update(widget, *args, **kwargs):
            updates.append(widget)
            return original_update(widget, *args, **kwargs)

        monkeypatch.setattr(MessageWidget, "update", count_update)
        backend.message_data["c00"].append(Message("sender", "new message", id="new-message"))
        await app._load_messages("c00", preserve_scroll=True)
        await wait_until(pilot, lambda: len(app._resources._message_widgets) == 4)

        assert updates == []
        assert all(app._resources._message_widgets[key] is widget for key, widget in original_widgets.items())
        assert app._resources._message_widgets[("new-message", "", 0)].message.text == "new message"


async def test_literal_wide_text_and_resize_keep_one_row_widget() -> None:
    backend, app = make_inbox(1)
    title = "[red]" + "界🙂" * 30 + "[/red]"
    preview = "[blue]" + "preview界🙂" * 20 + "[/blue]"
    backend.conversation_data = [Conversation("literal", title, preview)]
    async with app.run_test(size=(42, 24)) as pilot:
        await wait_until(pilot, lambda: len(app.query(ConversationItem)) == 1)
        item = app.query_one(ConversationItem)
        assert item.title_text == title
        assert item.preview_text == preview
        assert not list(item.children)
        for width in (42, 28, 90):
            await pilot.resize_terminal(width, 24)
            await wait_until(pilot, lambda: item.content_region.width > 0)
            for line_number in (0, 1):
                line = item.render_line(line_number)
                assert line.cell_length <= item.content_region.width
                assert line.text.endswith("…")
                assert "\ufffd" not in line.text
            assert item.size.height == 3
        assert "[red]" in item.render_line(0).text
        assert "[blue]" in item.render_line(1).text


async def test_seeded_random_lists_match_fresh_rows_and_highlight() -> None:
    rng = random.Random(20241224)
    backend, app = make_inbox(10)
    async with app.run_test(size=(100, 30)) as pilot:
        await wait_until(pilot, lambda: len(app.query(ConversationItem)) == 10)
        for step in range(200):
            previous_rows = {item.conversation_id: item for item in app.query(ConversationItem)}
            previous_id = app._selected_id or app._conversation_state.highlighted_id
            count = rng.randrange(0, 11)
            selected = rng.sample(backend.conversation_data, count)
            rng.shuffle(selected)
            desired = [
                Conversation(
                    conversation.id,
                    f"{conversation.title} [{step}]" if rng.random() < 0.25 else conversation.title,
                    f"{conversation.preview} {step}" if rng.random() < 0.25 else conversation.preview,
                )
                for conversation in selected
            ]
            expected_index = next(
                (index for index, conversation in enumerate(desired) if conversation.id == previous_id),
                None,
            )
            if expected_index is None and desired:
                expected_index = 0
            expected_highlight = desired[expected_index].id if expected_index is not None else None

            await apply_conversations(app, pilot, desired)
            fresh = [ConversationItem(conversation) for conversation in desired]
            assert row_values(app) == [
                (item.conversation_id, item.title_text, item.preview_text) for item in fresh
            ]
            assert_highlight(app, expected_highlight)
            for conversation_id, item in previous_rows.items():
                if conversation_id in row_ids(app):
                    assert next(row for row in app.query(ConversationItem) if row.conversation_id == conversation_id) is item


async def test_refresh_error_clears_when_refresh_works_again(monkeypatch) -> None:
    backend, app = make_inbox(3, message_count=1)
    app.AUTO_REFRESH_SECONDS = 999
    async with app.run_test(size=(100, 30)) as pilot:
        await wait_until(pilot, lambda: len(app.query(ConversationItem)) == 3)
        status = app.query_one("#status", Static)
        working = backend.conversations

        async def failing():
            raise RuntimeError("network down")

        monkeypatch.setattr(backend, "conversations", failing)
        await app._controllers.refresh._refresh_all()
        assert "network down" in str(status.content) and status.has_class("error")
        monkeypatch.setattr(backend, "conversations", working)
        await app._controllers.refresh._refresh_all()
        assert "Refresh failed" not in str(status.content)
        assert not status.has_class("error")
