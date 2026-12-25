"""Album follow-ups: selection scroll visibility, help line, popup hint.

Helpers are imported from test_media_group to avoid duplication.
"""

from __future__ import annotations

from textual.widgets import Static

from m_tui.app import ConversationView
from m_tui.media_viewer import MediaViewer
from m_tui.models import Message
from test_media_group import (
    _Backend,
    _app,
    _jpeg,
    _open,
    _photo,
    _select_tile,
    _settle_media,
    _until,
)





async def test_selection_scroll_keeps_selected_tile_fully_visible(tmp_path) -> None:
    """The selected tile must never sit cut off at the viewport edge."""
    messages = [
        Message(sender="Ann", text=f"line {i}", id=f"l{i}", timestamp_ms=1000 + i)
        for i in range(4)
    ] + [
        _photo(f"p{i}", f"p{i}", ts=1_000_000 + i * 5000) for i in range(6)
    ] + [Message(sender="You", text="nice ones", id="n", from_me=True, timestamp_ms=2_000_000)]
    for size in ((125, 65), (125, 40), (60, 40)):
        app, pilot = None, None
        backend_messages = list(messages)
        attachments = {
            f"p{i}": _jpeg(tmp_path / f"vis{size[0]}x{size[1]}_{i}.jpg",
                           size=(400 + i * 137, 300 + i * 91))
            for i in range(6)
        }
        backend = _Backend(backend_messages, attachments)
        app = _app(backend)
        async with app.run_test(size=size) as pilot:
            await _open(app, pilot)
            await _settle_media(pilot, app)
            app.query_one("#composer").focus()
            view = app.query_one("#conversation", ConversationView)
            keys = (
                ["up", "right", "left", "up", "up"]
                + ["left"] * 5
                + ["right"] * 5
                + ["up", "down", "left", "left", "down"]
            )
            for key in keys:
                await pilot.press(key)
                await pilot.pause(0.15)
                cursor = app._selection_state.message_cursor_id
                if cursor is None:
                    continue
                album_index = app._selection_state.album_cursor.get(cursor, 0)
                widgets = [
                    w for w in app._resources._message_widgets.values()
                    if w.message.id == cursor
                ]
                if not widgets:
                    continue
                widget = widgets[min(album_index, len(widgets) - 1)]
                region = widget.region
                viewport = view.scrollable_content_region
                assert region.y >= viewport.y, (
                    f"{size} key={key} cursor={cursor}: top cut off "
                    f"(y={region.y} < {viewport.y})"
                )
                assert region.bottom <= viewport.bottom, (
                    f"{size} key={key} cursor={cursor}: bottom cut off "
                    f"(bottom={region.bottom} > {viewport.bottom})"
                )


async def test_help_line_mentions_left_right_photos_in_group(tmp_path) -> None:
    messages = [
        _photo("p1", "p1", ts=1_000),
        _photo("p2", "p2", ts=2_000),
        Message(sender="Ann", text="plain text", id="t1", timestamp_ms=9_000),
    ]
    attachments = {"p1": _jpeg(tmp_path / "h1.jpg"), "p2": _jpeg(tmp_path / "h2.jpg")}
    backend = _Backend(messages, attachments)
    app = _app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await _settle_media(pilot, app)

        def shortcuts_text() -> str:
            return app.query_one("#shortcuts", Static).content.plain

        # A tile inside a group: the help line mentions Left/Right photos.
        group = app._resources._media_groups[0]
        _select_tile(app, group.tile_keys[0])
        await _until(pilot, lambda: app._selection_state.message_cursor_id == "p1")
        await pilot.pause(0.1)
        assert "Left/Right photos" in shortcuts_text()

        # A plain text message (not in a group): no photos hint.
        _select_tile(app, ("t1", "", 0))
        await _until(pilot, lambda: app._selection_state.message_cursor_id == "t1")
        await pilot.pause(0.1)
        assert "Left/Right photos" not in shortcuts_text()


async def test_popup_hint_shows_position_and_arrow_keys(tmp_path) -> None:
    messages = [
        _photo("p1", "p1", ts=1_000),
        _photo("p2", "p2", ts=2_000),
        _photo("p3", "p3", ts=3_000),
    ]
    attachments = {
        "p1": _jpeg(tmp_path / "pop1.jpg"),
        "p2": _jpeg(tmp_path / "pop2.jpg"),
        "p3": _jpeg(tmp_path / "pop3.jpg"),
    }
    backend = _Backend(messages, attachments)
    app = _app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await _settle_media(pilot, app)
        group = app._resources._media_groups[0]
        _select_tile(app, group.tile_keys[0])
        await _until(pilot, lambda: app._resources._message_widgets[group.tile_keys[0]]._selected)
        await app._controllers.viewer._open_selected_media()
        await _until(pilot, lambda: isinstance(app.screen, MediaViewer))
        viewer = app.screen
        hint = viewer.query_one("#viewer-hint").content.plain
        assert hint == "1/3 | Left/Right/wheel step | Esc closes"
        await pilot.press("right")
        await _until(
            pilot,
            lambda: "2/3" in viewer.query_one("#viewer-hint").content.plain,
        )
        assert viewer.query_one("#viewer-hint").content.plain == (
            "2/3 | Left/Right/wheel step | Esc closes"
        )
