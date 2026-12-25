from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from PIL import Image as PILImage
from textual_image._terminal import get_cell_size

from test_inline_video import _Backend, _app, _until
from m_tui.app import ConversationView, MessengerApp
from m_tui.media import (
    MAX_AUTO_DOWNLOAD_BYTES,
    media_cache_key,
    probe_video_metadata,
)
from m_tui.media_group import TILE_HEIGHT, TILE_PADDING
from m_tui.media_size import (
    SINGLE_MEDIA_MAX_HEIGHT,
    UNKNOWN_MEDIA_PIXEL_SIZE,
    media_cell_box,
)
from m_tui.models import Message


pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe not installed",
)

_EXPECTED_SIZES = {
    "portrait": (720, 1280),
    "rotated_portrait": (720, 1280),
    "landscape": (1280, 720),
    "square": (720, 720),
    "anamorphic": (1024, 576),
}

_GIF_SIZES = {
    "gif_portrait": (90, 160),
    "gif_landscape": (320, 180),
}


def _run_media(args: list[str]) -> None:
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    subprocess.run(args, check=True, capture_output=True, timeout=30, env=env)


def _make_clip(path: Path, size: str, *, sar: str | None = None) -> None:
    args = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"testsrc2=duration=1:size={size}:rate=10",
    ]
    if sar is not None:
        args.extend(["-vf", f"setsar={sar}"])
    args.extend([
        "-an", "-c:v", "libx264", "-preset", "ultrafast",
        "-pix_fmt", "yuv420p", str(path),
    ])
    _run_media(args)


def _make_gif(path: Path, size: str) -> None:
    _run_media([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"testsrc2=duration=1:size={size}:rate=10",
        "-loop", "0", str(path),
    ])


@pytest.fixture(scope="module")
def shape_clips(tmp_path_factory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("video-shape")
    clips = {
        "portrait": root / "portrait.mp4",
        "rotated_portrait": root / "rotated-portrait.mp4",
        "landscape": root / "landscape.mp4",
        "square": root / "square.mp4",
        "anamorphic": root / "anamorphic.mp4",
    }
    _make_clip(clips["portrait"], "720x1280")
    rotated_base = root / "rotated-base.mp4"
    _make_clip(rotated_base, "1280x720")
    _run_media([
        "ffmpeg", "-y", "-v", "error", "-display_rotation", "90",
        "-i", str(rotated_base), "-c", "copy", str(clips["rotated_portrait"]),
    ])
    _make_clip(clips["landscape"], "1280x720")
    _make_clip(clips["square"], "720x720")
    _make_clip(clips["anamorphic"], "720x576", sar="64/45")
    clips["gif_portrait"] = root / "portrait.gif"
    clips["gif_landscape"] = root / "landscape.gif"
    _make_gif(clips["gif_portrait"], "90x160")
    _make_gif(clips["gif_landscape"], "320x180")
    return clips


def _video_message(
    message_id: str, attachment_id: str, path: Path, *, timestamp_ms: int = 0
) -> Message:
    # Keep automatic download/poster decoding from learning the size before
    # the test starts playback. The direct inline start uses this local clip.
    return Message(
        sender="Ann",
        text=f"Shared a video: {path.name}",
        id=message_id,
        attachment_id=attachment_id,
        attachment_kind="video",
        attachment_size=MAX_AUTO_DOWNLOAD_BYTES + 1,
        timestamp_ms=timestamp_ms,
    )


def _gif_message(
    message_id: str, attachment_id: str, path: Path, *, timestamp_ms: int = 0
) -> Message:
    # Same unknown-size reservation as videos: the poster slot is mounted
    # before the GIF's own dimensions are learned.
    return Message(
        sender="Ann",
        text=f"Shared a GIF: {path.name}",
        id=message_id,
        attachment_id=attachment_id,
        attachment_kind="image",
        attachment_size=MAX_AUTO_DOWNLOAD_BYTES + 1,
        timestamp_ms=timestamp_ms,
    )


async def _open_unknown(app: MessengerApp, pilot, widget_count: int) -> None:
    await pilot.pause(0.1)
    await app._open_conversation("t1")
    await _until(
        pilot,
        lambda: app._conversation_state.rendered_thread_id == "t1"
        and len(app._resources._message_widgets) >= widget_count,
    )
    view = app.query_one("#conversation", ConversationView)
    view.release_anchor()
    view.scroll_to(y=0, animate=False)
    await pilot.pause(0.05)


async def _seed_posters(
    app: MessengerApp, pilot, entries, *, detected: str = "video"
) -> None:
    """Mount real poster widgets while reserving the unknown-size box."""
    for message, path, metadata in entries:
        cache_key = media_cache_key("t1", str(message.attachment_id))
        widget = app._controllers.messages._message_widget_for(message)
        assert widget is not None
        app._media_state.media_ready[cache_key] = path
        app._media_state.media_detected[cache_key] = detected
        app._media_state.media_duration[cache_key] = metadata.duration
        app._media_state.media_poster_images[cache_key] = PILImage.new(
            "RGB", (metadata.width, metadata.height)
        )
        app._viewport_state.media_manual_wanted.add(cache_key)
        app._viewport_state.media_manual_widgets.add(widget.widget_key)
        message.attachment_width, message.attachment_height = UNKNOWN_MEDIA_PIXEL_SIZE
    for message, _path, _metadata in entries:
        app._controllers.presentation._refresh_media_item("t1", media_cache_key("t1", str(message.attachment_id)))
    await pilot.pause(0.05)
    for message, _path, _metadata in entries:
        message.attachment_width = 0
        message.attachment_height = 0


def _single_box(app: MessengerApp, pixel_size: tuple[int, int]) -> tuple[int, int]:
    return media_cell_box(
        pixel_size, app._media_available_width(), SINGLE_MEDIA_MAX_HEIGHT
    )


def _tile_box(app: MessengerApp, pixel_size: tuple[int, int]) -> tuple[int, int]:
    return media_cell_box(
        pixel_size,
        max(1, app._media_available_width() - 2 * TILE_PADDING),
        TILE_HEIGHT,
        tile=True,
    )


def _player_box(player) -> tuple[int, int]:
    return player.widget.cell_width, player.widget.cell_height


def _assert_display_ratio(player, width: int, height: int) -> None:
    cell = get_cell_size()
    actual_width = player.widget.cell_width * cell.width
    actual_height = player.widget.cell_height * cell.height
    ratio = width / height
    # Whole rows round by half a row, which is ratio times as wide in pixels.
    assert abs(actual_width - actual_height * ratio) <= max(cell.width, cell.height / 2 * ratio)
    assert abs(actual_height - actual_width / ratio) <= cell.height


def _start(app: MessengerApp, message: Message, path: Path, metadata) -> None:
    # Looping one-second clips stay alive while start, stop, and replay are
    # asserted. No live service or user cache is involved.
    app._controllers.playback._start_inline_video("t1", message, path, metadata, True)


@pytest.mark.parametrize("name", list(_EXPECTED_SIZES))
async def test_inline_player_uses_displayed_shape(name: str, shape_clips) -> None:
    path = shape_clips[name]
    message = _video_message("v", "a", path)
    after = Message(sender="Ann", text="after", id="after")
    backend = _Backend([message, after], {"a": path})
    app = _app(backend)
    async with app.run_test(size=(60, 32)) as pilot:
        await _open_unknown(app, pilot, 2)
        metadata = probe_video_metadata(path)
        assert (metadata.width, metadata.height) == _EXPECTED_SIZES[name]
        await _seed_posters(app, pilot, [(message, path, metadata)])
        cache_key = media_cache_key("t1", "a")
        assert cache_key not in app._media_state.media_learned_sizes
        widget = app._controllers.messages._message_widget_for(message)
        neighbour = app._controllers.messages._message_widget_for(after)
        assert widget is not None and widget._image_widget is not None
        assert neighbour is not None
        reserved = widget._media_cell_size
        assert reserved == _single_box(app, UNKNOWN_MEDIA_PIXEL_SIZE)
        neighbour_y = app._view_region(neighbour).y

        expected = _single_box(app, (metadata.width, metadata.height))
        assert expected != reserved
        item_key = app._controllers.media_layout._media_item_key(cache_key, widget.widget_key)

        _start(app, message, path, metadata)
        player = app._inline_player
        assert player is not None
        first_box = _player_box(player)
        assert first_box == expected
        _assert_display_ratio(player, metadata.width, metadata.height)
        assert app._viewport_state.pending_media_boxes[item_key] == expected
        await pilot.pause(0.05)
        assert app._view_region(neighbour).y == neighbour_y

        app._stop_inline()
        assert app._viewport_state.pending_media_boxes[item_key] == expected
        await pilot.pause(0.05)
        assert app._view_region(neighbour).y == neighbour_y

        _start(app, message, path, metadata)
        replay = app._inline_player
        assert replay is not None
        assert _player_box(replay) == first_box
        _assert_display_ratio(replay, metadata.width, metadata.height)
        await pilot.pause(0.05)
        assert app._view_region(neighbour).y == neighbour_y
        app._stop_inline()
        assert app._viewport_state.pending_media_boxes[item_key] == expected
        await pilot.pause(0.05)
        assert app._view_region(neighbour).y == neighbour_y

        # The deferred correction is intentionally allowed to change height
        # only after playback has stopped and the settle timer has fired.
        await _until(pilot, lambda: widget._media_cell_size == expected, timeout=3)


async def test_taller_displayed_box_is_fitted_to_reserved_rows(shape_clips) -> None:
    path = shape_clips["portrait"]
    message = _video_message("v", "a", path)
    after = Message(sender="Ann", text="after", id="after")
    app = _app(_Backend([message, after], {"a": path}))
    async with app.run_test(size=(60, 32)) as pilot:
        await _open_unknown(app, pilot, 2)
        metadata = probe_video_metadata(path)
        await _seed_posters(app, pilot, [(message, path, metadata)])
        widget = app._controllers.messages._message_widget_for(message)
        neighbour = app._controllers.messages._message_widget_for(after)
        assert widget is not None and widget._image_widget is not None
        assert neighbour is not None
        cache_key = media_cache_key("t1", "a")
        item_key = app._controllers.media_layout._media_item_key(cache_key, widget.widget_key)
        reserved = _single_box(app, (1280, 720))
        desired = _single_box(app, _EXPECTED_SIZES["portrait"])
        assert desired[1] > reserved[1]
        app._viewport_state.media_cell_sizes[item_key] = reserved
        widget._media_cell_size = reserved
        slot = widget._image_widget or widget._media_placeholder
        assert slot is not None
        slot.styles.width = reserved[0]
        slot.styles.height = reserved[1]
        slot._cell_box = reserved
        slot.refresh(layout=True)
        await pilot.pause(0.05)
        neighbour_y = app._view_region(neighbour).y

        _start(app, message, path, metadata)
        player = app._inline_player
        assert player is not None
        assert _player_box(player)[1] == reserved[1]
        _assert_display_ratio(player, metadata.width, metadata.height)
        assert app._viewport_state.pending_media_boxes[item_key] == desired
        await pilot.pause(0.05)
        assert app._view_region(neighbour).y == neighbour_y
        first_box = _player_box(player)

        app._stop_inline()
        assert app._viewport_state.pending_media_boxes[item_key] == desired
        await pilot.pause(0.05)
        assert app._view_region(neighbour).y == neighbour_y
        _start(app, message, path, metadata)
        replay = app._inline_player
        assert replay is not None and _player_box(replay) == first_box
        app._stop_inline()


async def test_album_tile_uses_displayed_shape_and_keeps_following_row(shape_clips) -> None:
    portrait = shape_clips["portrait"]
    square = shape_clips["square"]
    first = _video_message("v1", "a1", portrait, timestamp_ms=1_000)
    second = _video_message("v2", "a2", square, timestamp_ms=2_000)
    after = Message(sender="Ann", text="after", id="after")
    app = _app(_Backend([first, second, after], {"a1": portrait, "a2": square}))
    async with app.run_test(size=(100, 40)) as pilot:
        await _open_unknown(app, pilot, 3)
        widget = app._controllers.messages._message_widget_for(first)
        neighbour = app._controllers.messages._message_widget_for(after)
        assert widget is not None and widget._tile_mode
        assert neighbour is not None
        cache_key = media_cache_key("t1", "a1")
        assert cache_key not in app._media_state.media_learned_sizes
        assert widget._media_cell_size == _tile_box(app, UNKNOWN_MEDIA_PIXEL_SIZE)
        neighbour_y = app._view_region(neighbour).y

        metadata = probe_video_metadata(portrait)
        assert (metadata.width, metadata.height) == _EXPECTED_SIZES["portrait"]
        expected = _tile_box(app, (metadata.width, metadata.height))
        item_key = app._controllers.media_layout._media_item_key(cache_key, widget.widget_key)
        _start(app, first, portrait, metadata)
        player = app._inline_player
        assert player is not None
        first_box = _player_box(player)
        assert first_box == expected
        _assert_display_ratio(player, metadata.width, metadata.height)
        assert app._viewport_state.pending_media_boxes[item_key] == expected
        await pilot.pause(0.05)
        assert app._view_region(neighbour).y == neighbour_y

        app._stop_inline()
        assert app._viewport_state.pending_media_boxes[item_key] == expected
        await pilot.pause(0.05)
        assert app._view_region(neighbour).y == neighbour_y
        _start(app, first, portrait, metadata)
        replay = app._inline_player
        assert replay is not None and _player_box(replay) == first_box
        app._stop_inline()
        await _until(pilot, lambda: widget._media_cell_size == expected, timeout=3)


@pytest.mark.parametrize("name", list(_GIF_SIZES))
async def test_inline_gif_uses_displayed_shape_and_keeps_following_row(
    name: str, shape_clips
) -> None:
    path = shape_clips[name]
    message = _gif_message("g", "a", path)
    after = Message(sender="Ann", text="after", id="after")
    app = _app(_Backend([message, after], {"a": path}))
    async with app.run_test(size=(60, 32)) as pilot:
        await _open_unknown(app, pilot, 2)
        metadata = probe_video_metadata(path)
        assert (metadata.width, metadata.height) == _GIF_SIZES[name]
        await _seed_posters(app, pilot, [(message, path, metadata)], detected="gif")
        cache_key = media_cache_key("t1", "a")
        assert cache_key not in app._media_state.media_learned_sizes
        widget = app._controllers.messages._message_widget_for(message)
        neighbour = app._controllers.messages._message_widget_for(after)
        assert widget is not None and widget._image_widget is not None
        assert neighbour is not None
        reserved = _single_box(app, UNKNOWN_MEDIA_PIXEL_SIZE)
        assert widget._media_cell_size == reserved
        expected = _single_box(app, (metadata.width, metadata.height))
        assert expected != reserved
        neighbour_y = app._view_region(neighbour).y
        # A looping GIF is not seekable, so it never raises the seek bar.
        assert not widget._seek_bar_visible

        _start(app, message, path, metadata)
        player = app._inline_player
        assert player is not None and player.loop
        assert player.reader is not None
        assert "-stream_loop" in player.reader.args
        await _until(pilot, lambda: player.widget.frames_displayed > 0, timeout=5)
        assert not player.stopped
        assert not widget._seek_bar_visible
        first_box = _player_box(player)
        assert first_box == expected
        _assert_display_ratio(player, metadata.width, metadata.height)
        await pilot.pause(0.05)
        assert app._view_region(neighbour).y == neighbour_y
        assert not widget._seek_bar_visible

        app._stop_inline()
        assert not widget._seek_bar_visible
        await pilot.pause(0.05)
        assert app._view_region(neighbour).y == neighbour_y

        _start(app, message, path, metadata)
        replay = app._inline_player
        assert replay is not None
        assert not widget._seek_bar_visible
        assert _player_box(replay) == first_box
        _assert_display_ratio(replay, metadata.width, metadata.height)
        await pilot.pause(0.05)
        assert app._view_region(neighbour).y == neighbour_y

        app._stop_inline()
        assert not widget._seek_bar_visible
        await pilot.pause(0.05)
        assert app._view_region(neighbour).y == neighbour_y


async def test_album_mixed_tiles_use_displayed_shape_and_keep_following_row(
    shape_clips,
) -> None:
    portrait = shape_clips["rotated_portrait"]
    gif = shape_clips["gif_landscape"]
    first = _video_message("v", "a1", portrait, timestamp_ms=1_000)
    second = _gif_message("g", "a2", gif, timestamp_ms=2_000)
    after = Message(sender="Ann", text="after", id="after")
    app = _app(_Backend([first, second, after], {"a1": portrait, "a2": gif}))
    async with app.run_test(size=(100, 40)) as pilot:
        await _open_unknown(app, pilot, 3)
        video_widget = app._controllers.messages._message_widget_for(first)
        gif_widget = app._controllers.messages._message_widget_for(second)
        neighbour = app._controllers.messages._message_widget_for(after)
        assert video_widget is not None and video_widget._tile_mode
        assert gif_widget is not None and gif_widget._tile_mode
        assert neighbour is not None
        video_metadata = probe_video_metadata(portrait)
        gif_metadata = probe_video_metadata(gif)
        assert (video_metadata.width, video_metadata.height) == _EXPECTED_SIZES[
            "rotated_portrait"
        ]
        assert (gif_metadata.width, gif_metadata.height) == _GIF_SIZES["gif_landscape"]
        await _seed_posters(app, pilot, [(first, portrait, video_metadata)])
        await _seed_posters(app, pilot, [(second, gif, gif_metadata)], detected="gif")
        reserved = _tile_box(app, UNKNOWN_MEDIA_PIXEL_SIZE)
        assert video_widget._media_cell_size == reserved
        assert gif_widget._media_cell_size == reserved
        video_box = _tile_box(app, (video_metadata.width, video_metadata.height))
        gif_box = _tile_box(app, (gif_metadata.width, gif_metadata.height))
        assert video_box != reserved and gif_box != reserved
        neighbour_y = app._view_region(neighbour).y

        _start(app, first, portrait, video_metadata)
        player = app._inline_player
        assert player is not None
        video_first = _player_box(player)
        assert video_first == video_box
        assert video_first[1] <= TILE_HEIGHT
        _assert_display_ratio(player, video_metadata.width, video_metadata.height)
        await pilot.pause(0.05)
        assert app._view_region(neighbour).y == neighbour_y

        app._stop_inline()
        await pilot.pause(0.05)
        assert app._view_region(neighbour).y == neighbour_y

        _start(app, second, gif, gif_metadata)
        player = app._inline_player
        assert player is not None
        gif_first = _player_box(player)
        assert gif_first == gif_box
        assert gif_first[1] <= TILE_HEIGHT
        _assert_display_ratio(player, gif_metadata.width, gif_metadata.height)
        await pilot.pause(0.05)
        assert app._view_region(neighbour).y == neighbour_y

        app._stop_inline()
        await pilot.pause(0.05)
        assert app._view_region(neighbour).y == neighbour_y
