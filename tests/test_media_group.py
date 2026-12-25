"""Media group tests: side-by-side tiles, group keys, popup nav, culling."""

from __future__ import annotations

import asyncio
import shutil
import time
from pathlib import Path

import pytest
from PIL import Image as PILImage

import m_tui.app as app_module
from m_tui.app import ConversationView, MessageWidget, MessengerApp
from m_tui.media_group import compute_media_groups
from m_tui.media_viewer import MediaViewer
from m_tui.models import Conversation, Message, ReplyTo


# -- fakes -----------------------------------------------------------------


class _Backend:
    def __init__(self, messages: list[Message], attachments: dict[str, Path]) -> None:
        self.message_data = list(messages)
        self.attachments = attachments
        self.downloads: list[str] = []
        self.reacts: list[tuple[str, str]] = []
        self.replies: list[str] = []
        self.unsends: list[str] = []
        self.saves: list[str] = []

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def conversations(self) -> list[Conversation]:
        return [Conversation("t1", "Ann", "x")]

    async def messages(self, thread_id: str) -> list[Message]:
        return list(self.message_data)

    async def download(self, thread_id: str, attachment_id: str, path: str) -> None:
        self.downloads.append(attachment_id)
        await asyncio.sleep(0)
        shutil.copyfile(self.attachments[attachment_id], path)

    async def send(self, thread_id: str, text: str) -> None:
        pass

    async def reply(self, thread_id: str, message_id: str, text: str) -> None:
        self.replies.append(message_id)

    async def react(self, thread_id: str, message_id: str, emoji: str) -> None:
        self.reacts.append((message_id, emoji))

    async def unsend(self, thread_id: str, message_id: str) -> None:
        self.unsends.append(message_id)

    async def send_attachment(self, thread_id: str, path: str, *, image: bool) -> None:
        pass


def _jpeg(path: Path, size: tuple[int, int] = (400, 300), color=(40, 80, 120)) -> Path:
    image = PILImage.new("RGB", size, color)
    image.save(path, format="JPEG")
    return path


def _photo(message_id: str, attachment_id: str, ts: int = 0, **kwargs) -> Message:
    return Message(
        sender=kwargs.pop("sender", "Ann"),
        text=kwargs.pop("text", f"Shared a file: {attachment_id}.jpg"),
        id=message_id,
        attachment_id=attachment_id,
        attachment_kind=kwargs.pop("attachment_kind", "image"),
        timestamp_ms=ts,
        **kwargs,
    )


def _text(message_id: str, text: str = "hello") -> Message:
    return Message(sender="Ann", text=text, id=message_id)


def _app(backend: _Backend) -> MessengerApp:
    app = MessengerApp(backend, demo=True, inline_audio_output="null")
    app.AUTO_REFRESH_SECONDS = 60.0
    return app


async def _until(pilot, predicate, timeout: float = 15.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause(0.04)
            await asyncio.sleep(0.01)


async def _open(app: MessengerApp, pilot, thread: str = "t1") -> None:
    await pilot.pause(0.1)
    await app._open_conversation(thread)
    await _until(pilot, lambda: app._conversation_state.rendered_thread_id == thread)


async def _settle_media(pilot, app: MessengerApp) -> None:
    """Wait until media work drains and visible tiles have their pictures.

    Uses a short stability window instead of fixed sleeps: the debounced
    cull pass can enqueue more work after a queue looks drained, so the
    pipeline must stay quiet for a moment before the layout is stable.
    """
    view = app.query_one("#conversation", ConversationView)

    def drained() -> bool:
        return (
            not app._downloads.media_queue
            and not app._downloads.media_loading
            and not app._media_state.media_image_loading
            and not app._media_state.media_revalidating
        )

    def pictures_done() -> bool:
        viewport = view.scrollable_content_region
        visible = [
            w
            for w in app._resources._message_widgets.values()
            if w.message.attachment_id and w.region.overlaps(viewport)
        ]
        return all(
            w._image_widget is not None and w._image_widget.is_mounted for w in visible
        )

    stable_since: float | None = None
    async with asyncio.timeout(20.0):
        while True:
            if drained() and pictures_done():
                now = time.monotonic()
                if stable_since is None:
                    stable_since = now
                elif now - stable_since >= 0.25:
                    return
            else:
                stable_since = None
            await pilot.pause(0.05)


def _entries(app: MessengerApp):
    return app._compute_widget_keys(app._current_messages)


def _units(app: MessengerApp):
    return compute_media_groups(_entries(app))


def _select_tile(app: MessengerApp, key: tuple[str, str, int]) -> None:
    widget = app._resources._message_widgets[key]
    app._handle_message_click(key, widget._album_index)


# -- grouping rules (pure function) ----------------------------------------


def _group_sizes(messages: list[Message]) -> list[int]:
    entries = [
        (m, (str(m.id), str(m.attachment_id), 0), i, 1)
        for i, m in enumerate(messages)
    ]
    return [len(unit) for unit in compute_media_groups(entries)]


def test_same_id_album_groups() -> None:
    messages = [
        _photo("alb", "a1"),
        _photo("alb", "a2"),
        _photo("alb", "a3"),
    ]
    assert _group_sizes(messages) == [3]


def test_separate_id_group_within_60s() -> None:
    messages = [
        _photo("m1", "a1", ts=1_000),
        _photo("m2", "a2", ts=30_000),
        _photo("m3", "a3", ts=61_000),
    ]
    assert _group_sizes(messages) == [3]


def test_over_60s_apart_does_not_group() -> None:
    messages = [
        _photo("m1", "a1", ts=1_000),
        _photo("m2", "a2", ts=62_000),
    ]
    assert _group_sizes(messages) == [1, 1]


def test_different_sender_does_not_group() -> None:
    messages = [
        _photo("m1", "a1", ts=1_000),
        _photo("m2", "a2", ts=2_000, sender="Bob"),
    ]
    assert _group_sizes(messages) == [1, 1]


def test_text_in_between_does_not_group() -> None:
    messages = [
        _photo("m1", "a1", ts=1_000),
        _text("t1", "real text"),
        _photo("m2", "a2", ts=2_000),
    ]
    assert _group_sizes(messages) == [1, 1, 1]


def test_real_caption_does_not_chain() -> None:
    messages = [
        _photo("m1", "a1", ts=1_000, text="look at this"),
        _photo("m2", "a2", ts=2_000),
    ]
    assert _group_sizes(messages) == [1, 1]


def test_reply_quote_does_not_chain() -> None:
    messages = [
        _photo("m1", "a1", ts=1_000),
        _photo("m2", "a2", ts=2_000, reply_to=ReplyTo(sender="Ann", text="hi")),
    ]
    assert _group_sizes(messages) == [1, 1]


def test_missing_timestamps_do_not_group() -> None:
    messages = [
        _photo("m1", "a1"),
        _photo("m2", "a2"),
        _photo("m3", "a3", ts=0),
    ]
    assert _group_sizes(messages) == [1, 1, 1]


def test_unsent_does_not_group() -> None:
    messages = [
        _photo("m1", "a1", ts=1_000),
        _photo("m2", "a2", ts=2_000, unsent=True),
    ]
    assert _group_sizes(messages) == [1, 1]


def test_non_media_breaks_group() -> None:
    messages = [
        _photo("m1", "a1", ts=1_000),
        Message(sender="Ann", text="Shared a file: doc.pdf", id="f1",
                attachment_id="f1", attachment_kind="file", timestamp_ms=2_000),
        _photo("m2", "a2", ts=3_000),
    ]
    assert _group_sizes(messages) == [1, 1, 1]


# -- layout -----------------------------------------------------------------


async def _open_group_app(tmp_path: Path, messages: list[Message], size=(125, 65)):
    attachments = {}
    for index, message in enumerate(messages):
        if message.attachment_id:
            path = _jpeg(tmp_path / f"{index}.jpg", color=(index * 30 % 255, 80, 120))
            attachments[message.attachment_id] = path
    backend = _Backend(messages, attachments)
    app = _app(backend)
    return app, backend


async def test_tiles_share_row_and_wrap(tmp_path) -> None:
    """Tiles flow left to right on one row and wrap when they do not fit."""
    messages = [_photo("alb", f"a{i}") for i in range(4)]
    app, _backend = await _open_group_app(tmp_path, messages)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await _settle_media(pilot, app)
        assert len(app._resources._media_groups) == 1
        group = app._resources._media_groups[0]
        assert len(group.tile_keys) == 4
        regions = [app._resources._message_widgets[k].region for k in group.tile_keys]
        # 125 columns wide: two 34-column tiles per row -> rows of 2 + 2.
        assert regions[0].y == regions[1].y, "first two tiles share a row"
        assert regions[0].x < regions[1].x, "tiles flow left to right"
        assert regions[2].y > regions[0].y, "third tile wraps to a new row"
        assert regions[2].y == regions[3].y
        assert regions[2].x == regions[0].x
        # 2 columns between tiles.
        assert regions[1].x - (regions[0].x + regions[0].width) == 2


async def test_tiles_wrap_on_narrow_window(tmp_path) -> None:
    messages = [_photo("alb", f"a{i}") for i in range(4)]
    app, _backend = await _open_group_app(tmp_path, messages)
    async with app.run_test(size=(60, 30)) as pilot:
        await _open(app, pilot)
        await _settle_media(pilot, app)
        group = app._resources._media_groups[0]
        regions = [app._resources._message_widgets[k].region for k in group.tile_keys]
        # 60 columns wide: one tile per row.
        ys = [r.y for r in regions]
        assert len(set(ys)) == 4, f"expected one tile per row, got {ys}"
        assert all(r.width <= 60 for r in regions)


async def test_group_of_one_looks_like_today(tmp_path) -> None:
    """A single photo message renders as a plain full-width MessageWidget."""
    messages = [_photo("m1", "a1", ts=1_000), _text("t1")]
    app, _backend = await _open_group_app(tmp_path, messages)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await _settle_media(pilot, app)
        assert app._resources._media_groups == []
        widget = app._resources._message_widgets[("m1", "a1", 0)]
        assert not widget._tile_mode
        assert widget.parent is app.query_one("#conversation", ConversationView)
        # Single photos keep the 16-row cap, not the 12-row tile height.
        image = widget._image_widget
        assert image is not None
        assert image.region.height <= 16


async def test_counter_line(tmp_path) -> None:
    messages = [_photo("alb", f"a{i}") for i in range(3)]
    app, _backend = await _open_group_app(tmp_path, messages)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await _settle_media(pilot, app)
        group = app._resources._media_groups[0]
        assert group.counter_text() == "3 photos"
        _select_tile(app, group.tile_keys[1])
        await pilot.pause(0.3)
        assert group.counter_text() == "2/3"
        # No "[1/4]" style indicator inside tiles anymore.
        for key in group.tile_keys:
            tile = app._resources._message_widgets[key]
            assert not any(
                child.has_class("album-indicator") for child in tile.children
            )


async def test_one_sender_line_per_group(tmp_path) -> None:
    messages = [_photo("alb", f"a{i}") for i in range(3)]
    app, _backend = await _open_group_app(tmp_path, messages)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await _settle_media(pilot, app)
        group = app._resources._media_groups[0]
        headers = [
            child for child in group.children if child.has_class("group-header")
        ]
        assert len(headers) == 1
        assert "Ann" in headers[0].content.plain
        for key in group.tile_keys:
            tile = app._resources._message_widgets[key]
            assert not any(
                child.has_class("message-line") for child in tile.children
            )


# -- keys -------------------------------------------------------------------


async def _group_app_with_neighbors(tmp_path: Path):
    """album(3) - text - chain(2) - text, for navigation tests."""
    messages = [
        _photo("alb", "a1"),
        _photo("alb", "a2"),
        _photo("alb", "a3"),
        _text("t1", "middle"),
        _photo("b1", "b1", ts=1_000),
        _photo("b2", "b2", ts=2_000),
        _text("t2", "tail"),
    ]
    return await _open_group_app(tmp_path, messages)


async def test_left_right_move_between_tiles_stopping_at_ends(tmp_path) -> None:
    app, _backend = await _group_app_with_neighbors(tmp_path)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await _settle_media(pilot, app)
        group = app._resources._media_groups[0]
        _select_tile(app, group.tile_keys[0])
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "alb"
        assert app._selection_state.album_cursor["alb"] == 0

        app._controllers.selection._move_album_selection(-1)  # left at the start: stays
        await pilot.pause(0.2)
        assert app._selection_state.album_cursor["alb"] == 0

        app._controllers.selection._move_album_selection(1)
        await pilot.pause(0.2)
        assert app._selection_state.album_cursor["alb"] == 1
        selected = [
            k for k in group.tile_keys
            if app._resources._message_widgets[k].has_class("-tile-selected")
        ]
        assert selected == [group.tile_keys[1]], "only the selected tile is highlighted"
        # The accent border must not change the tile's size.
        sizes = {k: app._resources._message_widgets[k].region.size for k in group.tile_keys}
        app._controllers.selection._move_album_selection(-1)
        await pilot.pause(0.2)
        assert app._selection_state.album_cursor["alb"] == 0
        assert {k: app._resources._message_widgets[k].region.size for k in group.tile_keys} == sizes
        app._controllers.selection._move_album_selection(1)
        await pilot.pause(0.2)

        app._controllers.selection._move_album_selection(1)
        await pilot.pause(0.2)
        app._controllers.selection._move_album_selection(1)  # right at the end: stays
        await pilot.pause(0.2)
        assert app._selection_state.album_cursor["alb"] == 2


async def test_left_right_in_separate_id_group_moves_cursor_id(tmp_path) -> None:
    app, _backend = await _group_app_with_neighbors(tmp_path)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await _settle_media(pilot, app)
        chain = app._resources._media_groups[1]
        assert [k[0] for k in chain.tile_keys] == ["b1", "b2"]
        _select_tile(app, chain.tile_keys[0])
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "b1"
        app._controllers.selection._move_album_selection(1)
        await pilot.pause(0.2)
        # The cursor id is the selected tile's OWN message id.
        assert app._selection_state.message_cursor_id == "b2"
        app._controllers.selection._move_album_selection(1)  # end: stays
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "b2"


async def test_up_down_skip_tiles_and_enter_first_or_last(tmp_path) -> None:
    app, _backend = await _group_app_with_neighbors(tmp_path)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await _settle_media(pilot, app)
        album, chain = app._resources._media_groups

        # Stand on the text message between the groups.
        _select_tile(app, ("t1", "", 0))
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "t1"

        # Down enters the chain group from above: first tile.
        app._controllers.selection._move_message_selection(1)
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "b1"

        # Down again leaves the group for the next message (skips b2).
        app._controllers.selection._move_message_selection(1)
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "t2"

        # Up re-enters the chain from below: last tile.
        app._controllers.selection._move_message_selection(-1)
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "b2"

        # Up again skips b1 and lands on the text message.
        app._controllers.selection._move_message_selection(-1)
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "t1"

        # Up enters the album from below: last tile.
        app._controllers.selection._move_message_selection(-1)
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "alb"
        assert app._selection_state.album_cursor["alb"] == 2

        # Down enters the album from above: first tile.
        app._controllers.selection._move_message_selection(1)
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "t1"
        app._controllers.selection._move_message_selection(-1)
        await pilot.pause(0.2)
        assert app._selection_state.album_cursor["alb"] == 2
        app._controllers.selection._move_message_selection(1)
        await pilot.pause(0.2)
        app._controllers.selection._move_message_selection(-1)
        await pilot.pause(0.2)
        # From t1 moving up enters the album from below (last tile) again.
        assert app._selection_state.message_cursor_id == "alb"
        assert app._selection_state.album_cursor["alb"] == 2


async def test_mouse_click_selects_tile_under_pointer(tmp_path) -> None:
    app, _backend = await _group_app_with_neighbors(tmp_path)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await _settle_media(pilot, app)
        chain = app._resources._media_groups[1]
        key = chain.tile_keys[1]
        _select_tile(app, key)
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "b2"
        selected = [
            k for k in chain.tile_keys
            if app._resources._message_widgets[k].has_class("-tile-selected")
        ]
        assert selected == [key]


# -- actions hit the selected tile's message --------------------------------


async def test_actions_hit_selected_tiles_message_id(tmp_path) -> None:
    app, backend = await _group_app_with_neighbors(tmp_path)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await _settle_media(pilot, app)
        chain = app._resources._media_groups[1]
        _select_tile(app, chain.tile_keys[1])  # b2
        await pilot.pause(0.2)

        # react
        await app._controllers.message_actions._perform_message_action("t1", app._selection_state.message_cursor_id, "react", "👍")
        await pilot.pause(0.3)
        assert backend.reacts == [("b2", "👍")]

        # reply
        await app._controllers.message_actions._begin_reply()
        await pilot.pause(0.2)
        assert app._composer_state.reply_target is not None
        assert app._composer_state.reply_target[1] == "b2"
        app._controllers.composer._clear_reply_target()

        # unsend (own message only: make b2 ours)
        for message in backend.message_data:
            if message.id == "b2":
                message.from_me = True
                message.sender = "You"
        await app._load_messages("t1", preserve_scroll=True)
        await pilot.pause(0.3)
        _select_tile(app, chain.tile_keys[1])
        await pilot.pause(0.2)
        await app._controllers.message_actions._perform_message_action("t1", app._selection_state.message_cursor_id, "unsend")
        await pilot.pause(0.3)
        assert backend.unsends == ["b2"]


async def test_save_key_hits_selected_tiles_attachment(tmp_path) -> None:
    app, backend = await _group_app_with_neighbors(tmp_path)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await _settle_media(pilot, app)
        chain = app._resources._media_groups[1]
        _select_tile(app, chain.tile_keys[1])  # b2
        await pilot.pause(0.2)
        # F5 with a selection saves that tile's attachment directly.
        saved = []

        async def fake_open(thread_id, attachment_id):
            saved.append(attachment_id)

        app._controllers.attachments._open_save_destination = fake_open
        await app.action_save_attachment()
        await pilot.pause(0.2)
        assert saved == ["b2"]


# -- popup navigation --------------------------------------------------------


async def test_popup_left_right_steps_through_group_photos(tmp_path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("ffmpeg not installed")
    import subprocess

    video = tmp_path / "v.mp4"
    subprocess.run(
        [
            ffmpeg, "-v", "error", "-f", "lavfi", "-i",
            "testsrc=s=320x240:r=10:d=2", "-pix_fmt", "yuv420p", str(video),
        ],
        check=True,
    )
    messages = [
        _photo("p1", "p1", ts=1_000),
        _photo("p2", "p2", ts=2_000),
        _photo("p3", "p3", ts=3_000),
        _photo("v1", "v1", ts=4_000, attachment_kind="video"),
    ]
    attachments = {
        "p1": _jpeg(tmp_path / "p1.jpg"),
        "p2": _jpeg(tmp_path / "p2.jpg", color=(1, 2, 3)),
        "p3": _jpeg(tmp_path / "p3.jpg", color=(4, 5, 6)),
        "v1": video,
    }
    backend = _Backend(messages, attachments)
    app = _app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await _settle_media(pilot, app)
        group = app._resources._media_groups[0]
        assert len(group.tile_keys) == 4
        _select_tile(app, group.tile_keys[0])  # p1
        await _until(pilot, lambda: app._resources._message_widgets[group.tile_keys[0]]._selected)
        await app._controllers.viewer._open_selected_media()
        await _until(pilot, lambda: isinstance(app.screen, MediaViewer))
        viewer = app.screen
        hint = viewer.query_one("#viewer-hint")
        assert "1/3" in hint.content.plain

        def hint_has(text: str) -> bool:
            return text in viewer.query_one("#viewer-hint").content.plain

        await pilot.press("right")
        await _until(pilot, lambda: hint_has("2/3"))
        assert app._playback_state.media_viewer_widget == group.tile_keys[1]

        await pilot.press("right")
        await _until(pilot, lambda: hint_has("3/3"))

        # Right at the end stops (the video tile is skipped, not wrapped).
        await pilot.press("right")
        await pilot.pause(0.15)
        assert hint_has("3/3")

        await pilot.press("left")
        await _until(pilot, lambda: hint_has("2/3"))

        # Closing leaves the viewed tile selected.
        await pilot.press("escape")
        await _until(pilot, lambda: not isinstance(app.screen, MediaViewer))
        await _until(pilot, lambda: app._selection_state.message_cursor_id == "p2")


# -- inline video in a tile ---------------------------------------------------


async def test_inline_video_in_tile_keeps_layout(tmp_path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("ffmpeg not installed")
    import subprocess

    video = tmp_path / "v.mp4"
    subprocess.run(
        [
            ffmpeg, "-v", "error", "-f", "lavfi", "-i",
            "testsrc=s=320x240:r=10:d=3", "-pix_fmt", "yuv420p", str(video),
        ],
        check=True,
    )
    messages = [
        _photo("p1", "p1", ts=1_000),
        _photo("v1", "v1", ts=2_000, attachment_kind="video"),
        _photo("p2", "p2", ts=3_000),
    ]
    attachments = {
        "p1": _jpeg(tmp_path / "p1.jpg"),
        "p2": _jpeg(tmp_path / "p2.jpg"),
        "v1": video,
    }
    backend = _Backend(messages, attachments)
    app = _app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await _settle_media(pilot, app)
        group = app._resources._media_groups[0]
        assert len(group.tile_keys) == 3
        # Wait until every tile (including the video poster) has its picture
        # so the layout is stable before measuring.
        await _until(
            pilot,
            lambda: all(
                app._resources._message_widgets[k]._image_widget is not None
                for k in group.tile_keys
            ),
        )
        await pilot.pause(0.15)
        regions_before = {k: app._resources._message_widgets[k].region for k in group.tile_keys}
        group_region_before = group.region

        _select_tile(app, group.tile_keys[1])  # the video tile
        await _until(pilot, lambda: app._resources._message_widgets[group.tile_keys[1]]._selected)
        await app._controllers.viewer._open_selected_media()
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        await _until(pilot, lambda: player.position() > 0)
        # The player plays inside the tile box at the same size.
        tile = app._resources._message_widgets[group.tile_keys[1]]
        assert player.widget.cell_width == tile._media_cell_size[0]
        assert player.widget.cell_height == tile._media_cell_size[1]
        # No layout move when playback starts.
        assert {k: app._resources._message_widgets[k].region for k in group.tile_keys} == regions_before
        assert group.region == group_region_before

        # Playing survives selection moves inside the group.
        app._controllers.selection._move_album_selection(-1)
        await _until(pilot, lambda: app._selection_state.message_cursor_id == "p1")
        assert app._inline_player is player and not player.stopped
        app._controllers.selection._move_album_selection(1)
        await _until(pilot, lambda: app._selection_state.message_cursor_id == "v1")
        assert app._inline_player is player and not player.stopped

        # No layout move when playback stops.
        app._stop_inline()
        await _until(pilot, lambda: app._inline_player is None)
        await pilot.pause(0.15)
        assert {k: app._resources._message_widgets[k].region for k in group.tile_keys} == regions_before


# -- unsend of the middle tile ------------------------------------------------


async def test_unsend_of_middle_tile_keeps_other_tiles_mounted(tmp_path) -> None:
    messages = [
        _photo("m1", "a1", ts=1_000, sender="You", from_me=True),
        _photo("m2", "a2", ts=2_000, sender="You", from_me=True),
        _photo("m3", "a3", ts=3_000, sender="You", from_me=True),
    ]
    app, backend = await _open_group_app(tmp_path, messages)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await _settle_media(pilot, app)
        group = app._resources._media_groups[0]
        assert len(group.tile_keys) == 3

        # Unsend the middle tile's message.  The unsent message stays in the
        # list without an attachment, so it breaks the run: the two
        # remaining photos render as plain messages again (a group needs
        # consecutive media items).
        backend.message_data = [
            Message(sender=m.sender, text="Message unsent", id=m.id, unsent=True)
            if m.id == "m2" else m
            for m in backend.message_data
        ]
        await app._load_messages("t1", preserve_scroll=True)
        await pilot.pause(0.6)

        assert app._resources._media_groups == []
        assert ("m2", "a2", 0) not in app._resources._message_widgets
        for key in (("m1", "a1", 0), ("m3", "a3", 0)):
            widget = app._resources._message_widgets.get(key)
            assert widget is not None
            assert not widget._tile_mode
        # The unsent message shows its placeholder text.
        unsent_widget = app._resources._message_widgets[("m2", "", 0)]
        assert unsent_widget.message.unsent
        # The remaining photos still render their pictures.
        await _settle_media(pilot, app)
        for key in (("m1", "a1", 0), ("m3", "a3", 0)):
            assert app._resources._message_widgets[key]._image_widget is not None


# -- incoming messages do not remount tiles -----------------------------------


async def test_incoming_message_does_not_remount_existing_tiles(tmp_path) -> None:
    messages = [
        _photo("p1", "p1", ts=1_000),
        _photo("p2", "p2", ts=2_000),
        _text("t1", "tail"),
    ]
    app, backend = await _open_group_app(tmp_path, messages)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await _settle_media(pilot, app)
        group = app._resources._media_groups[0]
        widgets_before = {k: app._resources._message_widgets[k] for k in group.tile_keys}
        images_before = {
            k: app._resources._message_widgets[k]._image_widget for k in group.tile_keys
        }

        # A new photo arrives within the window: the group extends.
        new_path = _jpeg(tmp_path / "p3.jpg", color=(1, 2, 3))
        backend.attachments["p3"] = new_path
        backend.message_data.insert(2, _photo("p3", "p3", ts=3_000))
        await app._load_messages("t1", preserve_scroll=True)
        await pilot.pause(0.6)

        assert [k[0] for k in group.tile_keys] == ["p1", "p2", "p3"]
        for key, widget in widgets_before.items():
            assert app._resources._message_widgets.get(key) is widget, "tile widget remounted"
        for key, image in images_before.items():
            if image is not None:
                assert app._resources._message_widgets[key]._image_widget is image, (
                    "tile picture remounted"
                )

        # A plain text message arrives: nothing remounts either.
        backend.message_data.append(_text("t2", "new"))
        await app._load_messages("t1", preserve_scroll=True)
        await pilot.pause(0.4)
        for key, widget in widgets_before.items():
            assert app._resources._message_widgets.get(key) is widget


# -- culling across many groups ------------------------------------------------


async def test_80_photos_in_groups_idle_and_scroll_stability(tmp_path, monkeypatch) -> None:
    """80 photos in 20 groups of 4: idle decodes stay flat and scrolling in
    steps of 9 rows never moves the row being read by more than 1 row."""
    groups, per = 20, 4
    messages = []
    attachments = {}
    for g in range(groups):
        for p in range(per):
            index = g * per + p
            path = _jpeg(
                tmp_path / f"{index}.jpg",
                size=(1200, 900),
                color=(index * 37 % 255, index * 91 % 255, 90),
            )
            attachments[str(index)] = path
            messages.append(
                Message(
                    sender="A",
                    text=f"Shared a file: {index}",
                    id=f"g{g}",
                    attachment_id=str(index),
                    attachment_kind="image",
                )
            )
    messages.append(Message(sender="A", text="hi", id="z"))
    backend = _Backend(messages, attachments)

    decodes = 0
    original_load = app_module.load_display_image

    def counted_load(*args, **kwargs):
        nonlocal decodes
        decodes += 1
        return original_load(*args, **kwargs)

    monkeypatch.setattr("m_tui.app.load_display_image", counted_load)
    app = _app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await _settle_media(pilot, app)
        assert len(app._resources._media_groups) == groups

        # Wait until decode activity settles (extended-window loads finish),
        # then confirm idle produces no further decodes.
        last = -1
        stable = 0
        for _ in range(80):
            await pilot.pause(0.25)
            if decodes == last:
                stable += 1
                if stable >= 4:
                    break
            else:
                stable = 0
            last = decodes
        settled = decodes
        for _ in range(20):
            await pilot.pause(0.1)
        assert decodes == settled, "idle produced extra decodes"

        # Scroll up in steps of 9 rows; the row being read must not move.
        view = app.query_one("#conversation", ConversationView)
        bad: list[tuple[int, int]] = []
        missing = 0
        steps = 0
        while view.scroll_y > 0 and steps < 200:
            viewport = view.scrollable_content_region
            view.scroll_to(y=max(0, view.scroll_y - 9), animate=False)
            await pilot.pause()  # Measure the row after the requested scroll is rendered.
            ref = [
                w
                for w in app._resources._message_widgets.values()
                if w.region.y >= viewport.y + 2 and w.region.y < viewport.bottom - 2
            ]
            if not ref:
                await pilot.pause(0.2)
                continue
            ref = ref[0]
            y0 = ref.region.y
            await pilot.pause(0.35)
            y1 = ref.region.y
            steps += 1
            if abs(y1 - y0) > 1:
                bad.append((steps, y1 - y0))
            visible = [
                w
                for w in app._resources._message_widgets.values()
                if w.message.attachment_id and w.region.overlaps(viewport)
            ]
            missing += any(w._image_widget is None for w in visible)
        assert steps > 10, "scrolled through too few steps to be meaningful"
        assert not bad, f"row being read moved: {bad[:8]}"
        assert missing == 0, "visible tiles lost their pictures while scrolling"


async def test_prepend_extending_group_keeps_read_row(tmp_path) -> None:
    """Prepending older messages that extend a group at the top keeps the
    row being read in place (history hold works per tile)."""
    messages = [_photo("m1", "a1", ts=1_000), _photo("m2", "a2", ts=2_000)]
    messages += [_text(f"t{i}", f"line {i}") for i in range(40)]
    app, backend = await _open_group_app(tmp_path, messages)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await pilot.pause(0.5)
        view = app.query_one("#conversation", ConversationView)
        view.release_anchor()
        view.scroll_to(y=30, animate=False)
        await pilot.pause(0.3)
        assert view.scroll_y > 0
        # Reference widget in the middle of the viewport.
        viewport = view.scrollable_content_region
        ref = next(
            w
            for w in app._resources._message_widgets.values()
            if viewport.y + 2 <= w.region.y < viewport.bottom - 2
        )
        y0 = ref.region.y

        # Older messages arrive; the oldest two extend the top group.
        older = [
            _photo("old1", "o1", ts=500),
            _photo("old2", "o2", ts=700),
        ]
        for index, message in enumerate(older):
            backend.attachments[message.attachment_id] = _jpeg(
                tmp_path / f"old{index}.jpg"
            )
        backend.message_data = older + backend.message_data
        app._controllers.history._capture_history_hold("t1")
        await app._load_messages("t1", preserve_scroll=True)
        await _until(
            pilot,
            lambda: bool(app._resources._media_groups)
            and [k[0] for k in app._resources._media_groups[0].tile_keys][:2] == ["old1", "old2"],
        )
        # The group now starts with the older photos.
        group = app._resources._media_groups[0]
        assert [k[0] for k in group.tile_keys][:2] == ["old1", "old2"]
        assert abs(ref.region.y - y0) <= 1, (
            f"read row moved from {y0} to {ref.region.y}"
        )


# -- selected tile border rendering (FIX 1) -----------------------------------


async def test_selected_tile_border_rows_render_correctly(tmp_path) -> None:
    """The selected tile must show ┏━┓ on top, ┗━┛ on bottom, ┃ on sides.

    Regression test: with padding+outline, Textual's StylesCache reused the
    top padding strip (with outline) for the bottom row, drawing ┏━┓ at the
    bottom instead of ┗━┛.  The fix uses border: blank / border: heavy
    instead of padding + outline.
    """
    messages = [_photo("alb", f"a{i}") for i in range(3)]
    app, _backend = await _open_group_app(tmp_path, messages)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await _settle_media(pilot, app)
        group = app._resources._media_groups[0]
        key = group.tile_keys[0]
        _select_tile(app, key)
        await _until(pilot, lambda: app._resources._message_widgets[key]._selected)
        await pilot.pause(0.2)

        tile = app._resources._message_widgets[key]
        region = tile.region
        strips = app.screen._compositor.render_strips()
        # Find the strip for each row of the tile and check the border chars
        # at the tile's left and right edges.
        rows: list[str] = []
        for strip in strips:
            # Each strip is a list of (segment, style) or similar; we need
            # the text content.  render_strips returns Strip objects.
            text = strip.text if hasattr(strip, "text") else str(strip)
            rows.append(text)

        # Locate the tile's rows within the screen strips.
        top_row = region.y
        bottom_row = region.y + region.height - 1
        left_col = region.x
        right_col = region.x + region.width - 1

        def char_at(row: int, col: int) -> str:
            if row < 0 or row >= len(rows):
                return ""
            line = rows[row]
            if col < 0 or col >= len(line):
                return ""
            return line[col]

        # Top row: ┏ at left, ┓ at right.
        assert char_at(top_row, left_col) == "┏", (
            f"top-left: expected ┏, got {char_at(top_row, left_col)!r} "
            f"at ({top_row},{left_col})"
        )
        assert char_at(top_row, right_col) == "┓", (
            f"top-right: expected ┓, got {char_at(top_row, right_col)!r}"
        )
        # Bottom row: ┗ at left, ┛ at right (NOT ┏━┓ again).
        assert char_at(bottom_row, left_col) == "┗", (
            f"bottom-left: expected ┗, got {char_at(bottom_row, left_col)!r}"
        )
        assert char_at(bottom_row, right_col) == "┛", (
            f"bottom-right: expected ┛, got {char_at(bottom_row, right_col)!r}"
        )
        # Middle rows: ┃ on both sides.
        for row in range(top_row + 1, bottom_row):
            assert char_at(row, left_col) == "┃", (
                f"row {row} left: expected ┃, got {char_at(row, left_col)!r}"
            )
            assert char_at(row, right_col) == "┃", (
                f"row {row} right: expected ┃, got {char_at(row, right_col)!r}"
            )
