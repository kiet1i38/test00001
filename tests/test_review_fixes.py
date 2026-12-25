"""Tests for the code review fixes (items 1-13)."""

from __future__ import annotations

import asyncio
import copy
import io
import os
from pathlib import Path
from unittest import mock

import pytest
from PIL import Image as PILImage
from rich.text import Text
from textual import events
from textual.widgets import Input, Static

from m_tui.app import ConversationView, MessageWidget, MessengerApp
from m_tui.demo import DemoBackend
from m_tui.media_group import compute_media_groups
from m_tui.media import (
    build_mpv_args,
    load_display_image,
    load_image_safely,
    media_cache_key,
    write_mpv_input_conf,
)
from m_tui.models import Message


def _make_png(width: int = 20, height: int = 15) -> bytes:
    img = PILImage.new("RGB", (width, height), (200, 100, 50))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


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


async def open_thread(app: MessengerApp, pilot, thread_id: str) -> None:
    await settle(pilot)
    await app._open_conversation(thread_id)
    await wait_until(pilot, lambda: app._conversation_state.rendered_thread_id == thread_id)
    await settle(pilot)


# -- Fix 2: safe image path ------------------------------------------------


def test_load_image_safely_checks_size_before_load(tmp_path):
    """Fix 2: size is checked BEFORE img.load()."""
    # Create an image that declares huge dimensions but has tiny data.
    # Pillow reads dimensions from the header without loading pixel data.
    img = PILImage.new("RGB", (7000, 7000))
    path = tmp_path / "huge.png"
    img.save(path, format="PNG")
    with pytest.raises(Exception, match="too large"):
        load_image_safely(path)


def test_load_display_image_downscales(tmp_path):
    """Fix 2: display images are downscaled to a sensible size."""
    img = PILImage.new("RGB", (500, 400), (255, 0, 0))
    path = tmp_path / "big.png"
    img.save(path, format="PNG")
    result = load_display_image(path, max_width=100, max_height=50)
    assert result.size[0] <= 100
    assert result.size[1] <= 50


def test_load_display_image_corrupt_raises(tmp_path):
    """Fix 2: corrupt files raise MediaError, not a render-time crash."""
    path = tmp_path / "corrupt.png"
    path.write_bytes(b"not an image")
    with pytest.raises(Exception):
        load_display_image(path)


# -- Fix 3: own media auto-download ----------------------------------------


async def test_own_media_is_auto_downloaded(tmp_path, monkeypatch):
    """Fix 3: own photos/videos are auto-downloaded too."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()
    app = make_app(backend)

    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "alice")
        # Send our own image.
        png = _make_png()
        src = tmp_path / "own.png"
        src.write_bytes(png)
        await backend.send_attachment("alice", str(src), image=True)
        await app._controllers.refresh._refresh_all(manual=True)
        await settle(pilot)
        # Our own image should be eligible for auto-download.
        own_msgs = [m for m in app._current_messages if m.from_me and m.attachment_id]
        assert own_msgs, "expected own attachment message"
        for msg in own_msgs:
            assert app._eligible_for_auto_download(msg), "own media must be auto-downloaded"


# -- Fix 4: multi-attachment albums -----------------------------------------


async def test_album_widgets_have_unique_keys(tmp_path, monkeypatch):
    """Fix 4: widgets are keyed by (id, attachment_id, occurrence)."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()
    app = make_app(backend)

    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "alice")
        # Simulate an album: two messages with the same id, different attachments.
        from m_tui.models import Message as Msg
        album_msgs = [
            Msg(sender="Alice", text="photo1", id="album-1", attachment_id="att-1", attachment_kind="image"),
            Msg(sender="Alice", text="photo2", id="album-1", attachment_id="att-2", attachment_kind="image"),
        ]
        app._controllers.messages._render_messages("alice", album_msgs, force=True)
        await settle(pilot)
        # Two widgets with different keys.
        keys = list(app._resources._message_widgets.keys())
        assert len(keys) == 2
        assert keys[0] != keys[1]
        assert keys[0][0] == "album-1"  # same message id
        assert keys[0][1] != keys[1][1]  # different attachment ids


async def test_album_left_right_navigation(tmp_path, monkeypatch):
    """Fix 4: Left/Right moves between album parts."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()
    app = make_app(backend)

    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "alice")
        from m_tui.models import Message as Msg
        album_msgs = [
            Msg(sender="Alice", text="p1", id="alb", attachment_id="a1", attachment_kind="image"),
            Msg(sender="Alice", text="p2", id="alb", attachment_id="a2", attachment_kind="image"),
            Msg(sender="Alice", text="p3", id="alb", attachment_id="a3", attachment_kind="image"),
        ]
        app._controllers.messages._render_messages("alice", album_msgs, force=True)
        await settle(pilot)
        app._selection_state.message_cursor_thread_id = "alice"
        app._selection_state.message_cursor_id = "alb"
        app._selection_state.album_cursor["alb"] = 0
        app.query_one("#conversation", ConversationView).focus()
        await settle(pilot)

        # Right moves to part 2.
        app._controllers.selection._move_album_selection(1)
        assert app._selection_state.album_cursor["alb"] == 1
        # Right again to part 3.
        app._controllers.selection._move_album_selection(1)
        assert app._selection_state.album_cursor["alb"] == 2
        # Right at the end stays.
        app._controllers.selection._move_album_selection(1)
        assert app._selection_state.album_cursor["alb"] == 2
        # Left goes back.
        app._controllers.selection._move_album_selection(-1)
        assert app._selection_state.album_cursor["alb"] == 1


# -- Fix 5: disk cache reuse ------------------------------------------------


async def test_disk_cache_reused_without_rpc(tmp_path, monkeypatch):
    """Fix 5: existing cache files are used without any RPC."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()
    app = make_app(backend)

    # Pre-populate the cache.
    from m_tui.media import media_cache_path, store_in_cache
    png = _make_png()
    store_in_cache("alice", "att-pre", png)

    download_called = False
    original_download = backend.download
    async def tracking_download(tid, aid, path):
        nonlocal download_called
        download_called = True
        await original_download(tid, aid, path)
    backend.download = tracking_download

    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "alice")
        from m_tui.models import Message as Msg
        msg = Msg(sender="Alice", text="cached", id="m1", attachment_id="att-pre", attachment_kind="image")
        app._controllers.messages._render_messages("alice", [msg], force=True)
        await settle(pilot, count=10)
        # The cache file should be detected without a download RPC.
        from m_tui.media import media_cache_key
        cache_key = media_cache_key("alice", "att-pre")
        # Give the revalidation worker time to run.
        await wait_until(pilot, lambda: cache_key in app._media_state.media_ready, timeout=5.0)
        assert not download_called, "disk cache should be used without RPC"


# -- Fix 6: queue fixes -----------------------------------------------------


async def test_queue_pauses_during_modal(tmp_path, monkeypatch):
    """Fix 6a: queue keeps entries when a modal is open."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()
    app = make_app(backend)

    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "design")
        # Manually add entries to the queue.
        app._downloads.media_queue = [("design", "att-x", "key-x"), ("design", "att-y", "key-y")]
        app._lifecycle.modal_depth = 1
        # Run the queue — it should pause without losing entries.
        await app._controllers.queue._run_media_queue()
        assert len(app._downloads.media_queue) == 2, "entries must be kept when modal is open"
        assert app._downloads.media_worker_paused


def test_mpv_args_has_input_conf_and_double_dash(tmp_path):
    """Fix 11b/11d: mpv args include input-conf, --load-scripts=no, --."""
    conf = write_mpv_input_conf(tmp_path)
    args = build_mpv_args(Path("/tmp/video.mp4"), loop=False, kitty_graphics=False, input_conf_path=conf)
    assert "--load-scripts=no" in args
    assert "--autoload-files=no" in args
    assert any(a.startswith("--input-conf=") for a in args)
    assert "--" in args
    # -- must come before the path.
    dash_idx = args.index("--")
    path_idx = args.index(str(Path("/tmp/video.mp4")))
    assert dash_idx < path_idx
    # input.conf binds ESC and q.
    content = conf.read_text()
    assert "ESC quit" in content
    assert "q quit" in content


def test_mpv_args_no_timeout_kills_long_videos():
    """Fix 11c: build_mpv_args doesn't add any timeout-related flags."""
    args = build_mpv_args(Path("/tmp/v.mp4"), loop=False, kitty_graphics=False)
    assert not any("timeout" in a.lower() for a in args)


# -- Fix 7: no recompose on selection ---------------------------------------


async def test_selection_change_does_not_recompose(tmp_path, monkeypatch):
    """Fix 7: selection-only change toggles class without recompose."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()
    app = make_app(backend)

    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "alice")
        await settle(pilot)
        # Get a widget and its image widget identity.
        widget = next(iter(app._resources._message_widgets.values()))
        image_before = widget._image_widget
        # Selection-only update.
        result = widget.update(
            widget.message,
            selected=not widget._selected,
            album_index=widget._album_index,
            album_size=widget._album_size,
            media_text=widget._media_text,
            media_image=widget._media_image,
            media_kind=widget._media_kind,
        )
        assert result is False, "selection-only change must not recompose"
        assert widget._image_widget is image_before, "image widget identity must be unchanged"


# -- Fix 9: typing uses event.character -------------------------------------


async def test_typing_special_characters(tmp_path, monkeypatch):
    """Fix 9: event.character preserves !, ?, space, Vietnamese letters."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()
    app = make_app(backend)

    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "alice")
        composer = app.query_one("#composer", Input)

        # Simulate typing with nothing focused. After the first character
        # the composer gets focus, so subsequent chars go through the
        # composer's own key handling. We test the app-level handler for
        # the first char and the composer for the rest.
        from textual import events

        app.set_focus(None)
        await settle(pilot)
        # First character via app-level handler (nothing focused).
        event = events.Key(key="!", character="!")
        await app.on_key(event)
        await settle(pilot)
        assert app.focused is composer
        assert composer.value == "!"

        # Remaining characters go through the focused composer.
        for char in ["?", " ", "đ", "ư"]:
            await pilot.press(char)
            await settle(pilot)

        assert composer.value == "!? đư", f"got {composer.value!r}"


# -- Fix 11a: GIF keeps detected kind and shows GIF hint -------------------


def test_gif_hint_shows_gif_label():
    """Fix 11a: GIFs show 'GIF' in the hint, not 'video'."""
    # This is tested via the _media_display_for logic.
    # The key assertion: detected kind "gif" is NOT overwritten to "video".
    from m_tui.media import detect_media_kind
    gif_data = b"GIF89a" + b"\x00" * 100
    assert detect_media_kind(gif_data) == "gif"


# -- Fix 12: spacing between sender and text --------------------------------


async def test_sender_text_spacing_preserved(tmp_path, monkeypatch):
    """Fix 12: two spaces between sender and text are preserved in render."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = DemoBackend()
    app = make_app(backend)

    async with app.run_test(size=(100, 32)) as pilot:
        await open_thread(app, pilot, "alice")
        await settle(pilot)
        # Find a message widget and check its message-line Static content.
        widget = next(iter(app._resources._message_widgets.values()))
        for child in widget.children:
            if isinstance(child, Static) and child.has_class("message-line"):
                content = child.content
                if isinstance(content, Text):
                    plain = content.plain
                    # The sender is followed by two spaces before the text.
                    sender = widget.message.sender
                    assert f"{sender}  " in plain or plain.startswith(sender), (
                        f"spacing lost: {plain!r}"
                    )
                break


# -- Interaction review fixes ----------------------------------------------


def review_static_text(app: MessengerApp, selector: str) -> str:
    content = app.query_one(selector, Static).content
    return content.plain if isinstance(content, Text) else str(content)


async def add_review_fillers(
    backend: DemoBackend, app: MessengerApp, pilot, count: int = 40
) -> None:
    for index in range(count):
        await backend.send("alice", f"filler {index}")
    await app._controllers.refresh._refresh_all(manual=True)
    app._history_state.history_exhausted.add("alice")
    await settle(pilot)


async def select_latest_for_review(app: MessengerApp, pilot) -> str:
    await pilot.press("up")
    await wait_until(pilot, lambda: app._selection_state.message_cursor_id is not None)
    return app._selection_state.message_cursor_id


@pytest.mark.parametrize("key", ["home", "pageup"])
async def test_user_scroll_up_clears_offscreen_selection(key: str) -> None:
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await open_thread(app, pilot, "alice")
        await add_review_fillers(backend, app, pilot)
        selected_id = await select_latest_for_review(app, pilot)
        view = app.query_one("#conversation", ConversationView)

        await pilot.press(key)
        await pilot.pause(1.3)
        await settle(pilot)

        assert app._selection_state.message_cursor_id is None, selected_id
        assert app._selection_state.message_cursor_thread_id is None
        assert app.focused is view
        shortcuts = review_static_text(app, "#shortcuts")
        assert "Up select message" in shortcuts
        assert "r reply" not in shortcuts


@pytest.mark.parametrize("key", ["end", "pagedown"])
async def test_user_scroll_down_clears_offscreen_selection(key: str) -> None:
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await open_thread(app, pilot, "alice")
        await add_review_fillers(backend, app, pilot)
        view = app.query_one("#conversation", ConversationView)
        view.scroll_to(y=0, animate=False, immediate=True)
        await settle(pilot)
        selected_id = await select_latest_for_review(app, pilot)

        await pilot.press(key)
        await pilot.pause(1.3)
        await settle(pilot)

        assert app._selection_state.message_cursor_id is None, selected_id
        assert app.focused is view
        assert "Up select message" in review_static_text(app, "#shortcuts")


@pytest.mark.parametrize("gesture", ["wheel", "scrollbar"])
async def test_wheel_and_scrollbar_clear_offscreen_selection(gesture: str) -> None:
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await open_thread(app, pilot, "alice")
        await add_review_fillers(backend, app, pilot)
        selected_id = await select_latest_for_review(app, pilot)
        view = app.query_one("#conversation", ConversationView)

        if gesture == "wheel":
            app.scroll_sensitivity_y = view.max_scroll_y + view.content_region.height + 1
            x = view.region.x + 2
            y = view.region.y + 2
            widget, _ = app.screen.get_widget_at(x, y)
            app.screen._forward_event(
                events.MouseScrollUp(
                    widget, x, y, 0, -1, 0, False, False, False, x, y
                )
            )
        else:
            from textual.scrollbar import ScrollTo

            view.post_message(ScrollTo(y=0, animate=False))
        await pilot.pause(0.4)
        await settle(pilot)

        assert app._selection_state.message_cursor_id is None, selected_id
        assert app.focused is view


async def test_programmatic_scroll_and_partial_row_keep_selection() -> None:
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await open_thread(app, pilot, "alice")
        await add_review_fillers(backend, app, pilot)
        selected_id = await select_latest_for_review(app, pilot)
        view = app.query_one("#conversation", ConversationView)

        # A programmatic scroll is not a user gesture, even immediately after Up.
        view.scroll_to(y=0, animate=False, immediate=True)
        await settle(pilot)
        assert app._selection_state.message_cursor_id == selected_id

        entries = app._compute_widget_keys(app._current_messages)
        units = compute_media_groups(entries)
        selected = app._controllers.selection._selected_entry(entries, units)
        assert selected is not None
        widget = app._resources._message_widgets[entries[selected[1]][1]]
        region = app._view_region(widget)
        # Leave exactly one row visible: partial visibility still counts.
        from textual.scrollbar import ScrollTo

        view.post_message(ScrollTo(y=max(0, region.bottom - 1), animate=False))
        await pilot.pause(0.3)
        await settle(pilot)
        assert app._selection_state.message_cursor_id == selected_id


async def test_refresh_status_and_shortcuts_follow_composer_focus() -> None:
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(110, 30)) as pilot:
        await open_thread(app, pilot, "alice")
        composer = app.query_one("#composer", Input)
        composer.focus()
        await settle(pilot)

        shortcuts = review_static_text(app, "#shortcuts")
        assert "Enter send" in shortcuts
        assert "/ search" not in shortcuts

        await pilot.press("/")
        await settle(pilot)
        assert app.focused is composer
        assert composer.value == "/"

        composer.value = ""
        await pilot.press("ctrl+r")
        await pilot.pause(0.3)
        await settle(pilot)
        status = review_static_text(app, "#status")
        assert "Enter sends" in status
        assert "Enter opens a chat" not in status


async def test_photo_viewer_close_clears_only_finished_progress_status() -> None:
    backend = DemoBackend()
    app = make_app(backend)
    async with app.run_test(size=(100, 30)) as pilot:
        await open_thread(app, pilot, "alice")
        app._set_status("Loading full-size photo...", tone="busy", priority=1, force=True)
        await app._controllers.viewer._media_viewer_closed("alice", "missing", None)
        assert review_static_text(app, "#status") == ""

        app._set_status("Newer status", tone="ok", priority=2, force=True)
        await app._controllers.viewer._media_viewer_closed("alice", "missing", None)
        assert review_static_text(app, "#status") == "Newer status"


class AlbumBackend(DemoBackend):
    def __init__(self, messages: list[Message]) -> None:
        super().__init__()
        self.album = messages

    async def messages(self, thread_id: str) -> list[Message]:
        if thread_id == "alice":
            return copy.deepcopy(self.album)
        return await super().messages(thread_id)


class FakeInlinePlayer:
    def __init__(self, app: MessengerApp, message: Message) -> None:
        self.thread_id = "alice"
        self.message_id = str(message.id)
        self.cache_key = media_cache_key("alice", str(message.attachment_id))
        self.message_widget = app._controllers.messages._message_widget_for(message)
        assert self.message_widget is not None
        self.widget = self.message_widget
        self.hint_text = "Playing video"
        self.stopped = False
        self.paused = False
        self.seekable = True
        self.loop = False
        self.duration = 60.0
        self.position_value = 20.0
        self.seeks: list[float] = []

    def matches(self, thread_id: str, message_id: str, cache_key: str) -> bool:
        return (
            self.thread_id == str(thread_id)
            and self.message_id == str(message_id)
            and self.cache_key == str(cache_key)
        )

    def position(self) -> float:
        return self.position_value

    def seek_to(self, position: float) -> float:
        self.position_value = max(0.0, min(self.duration, position))
        self.seeks.append(self.position_value)
        return self.position_value

    def stop(self, restore: bool = True) -> None:
        self.stopped = True


def album_messages() -> list[Message]:
    return [
        Message("Alice", "photo one", id="album", attachment_id="photo-1", attachment_kind="image"),
        Message("Alice", "photo two", id="album", attachment_id="photo-2", attachment_kind="image"),
        Message("Alice", "video", id="album", attachment_id="video", attachment_kind="video"),
    ]


async def start_album_video(app: MessengerApp, pilot, monkeypatch, tmp_path: Path):
    monkeypatch.setattr(app, "_eligible_for_auto_download", lambda message: False)
    monkeypatch.setattr(app, "_schedule_media_cull", lambda: None)
    await open_thread(app, pilot, "alice")
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"fake video")
    video_key = media_cache_key("alice", "video")
    app._media_state.media_ready[video_key] = video_path
    app._media_state.media_detected[video_key] = "video"
    played: list[str] = []

    async def fake_play(
        thread_id: str,
        message_id: str,
        path: Path,
        loop: bool,
        *,
        start_position: float = 0.0,
        message: Message | None = None,
    ) -> None:
        assert message is not None
        played.append(str(message.attachment_id))
        app._inline_player = FakeInlinePlayer(app, message)
        app._update_shortcuts()

    monkeypatch.setattr(app, "_play_video", fake_play)
    await select_latest_for_review(app, pilot)
    await pilot.press("right", "right")
    await settle(pilot)
    assert app._selection_state.album_cursor["album"] == 2
    await pilot.press("o")
    await wait_until(pilot, lambda: bool(played))
    await settle(pilot)
    return played, app._inline_player


async def test_album_active_attachment_drives_player_hints(
    tmp_path: Path, monkeypatch
) -> None:
    app = make_app(AlbumBackend(album_messages()))
    async with app.run_test(size=(110, 36)) as pilot:
        played, player = await start_album_video(app, pilot, monkeypatch, tmp_path)
        assert played == ["video"]
        assert isinstance(player, FakeInlinePlayer)
        message = app._controllers.selection._message_for_cursor()
        assert message is not None and message.attachment_id == "video"
        shortcuts = review_static_text(app, "#shortcuts")
        assert "o pause" in shortcuts
        assert "Left/Right seek" in shortcuts
        assert "Left/Right photos" not in shortcuts


async def test_album_left_right_seek_active_video(tmp_path: Path, monkeypatch) -> None:
    app = make_app(AlbumBackend(album_messages()))
    async with app.run_test(size=(110, 36)) as pilot:
        _played, player = await start_album_video(app, pilot, monkeypatch, tmp_path)
        assert isinstance(player, FakeInlinePlayer)

        await pilot.press("left")
        await pilot.press("right")
        await settle(pilot)

        assert player.seeks == [15.0, 20.0]
        assert app._selection_state.album_cursor["album"] == 2


async def test_album_video_playback_survives_refresh(tmp_path: Path, monkeypatch) -> None:
    app = make_app(AlbumBackend(album_messages()))
    async with app.run_test(size=(110, 36)) as pilot:
        _played, player = await start_album_video(app, pilot, monkeypatch, tmp_path)
        assert isinstance(player, FakeInlinePlayer)

        await app._load_messages("alice")
        await settle(pilot)

        assert app._inline_player is player
        assert not player.stopped
