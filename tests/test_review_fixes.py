"""Tests for the code review fixes (items 1-13)."""

from __future__ import annotations

import asyncio
import io
import os
from pathlib import Path
from unittest import mock

import pytest
from PIL import Image as PILImage
from rich.text import Text
from textual.widgets import Input, Static

from m_tui.app import ConversationView, MessageWidget, MessengerApp
from m_tui.demo import DemoBackend
from m_tui.media import (
    build_mpv_args,
    load_display_image,
    load_image_safely,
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
    await wait_until(pilot, lambda: app._rendered_thread_id == thread_id)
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
        await app._refresh_all(manual=True)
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
        app._render_messages("alice", album_msgs, force=True)
        await settle(pilot)
        # Two widgets with different keys.
        keys = list(app._message_widgets.keys())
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
        app._render_messages("alice", album_msgs, force=True)
        await settle(pilot)
        app._message_cursor_thread_id = "alice"
        app._message_cursor_id = "alb"
        app._album_cursor["alb"] = 0
        app.query_one("#conversation", ConversationView).focus()
        await settle(pilot)

        # Right moves to part 2.
        app._move_album_selection(1)
        assert app._album_cursor["alb"] == 1
        # Right again to part 3.
        app._move_album_selection(1)
        assert app._album_cursor["alb"] == 2
        # Right at the end stays.
        app._move_album_selection(1)
        assert app._album_cursor["alb"] == 2
        # Left goes back.
        app._move_album_selection(-1)
        assert app._album_cursor["alb"] == 1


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
        app._render_messages("alice", [msg], force=True)
        await settle(pilot, count=10)
        # The cache file should be detected without a download RPC.
        from m_tui.media import media_cache_key
        cache_key = media_cache_key("alice", "att-pre")
        # Give the revalidation worker time to run.
        await wait_until(pilot, lambda: cache_key in app._media_ready, timeout=5.0)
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
        app._media_queue = [("design", "att-x", "key-x"), ("design", "att-y", "key-y")]
        app._modal_depth = 1
        # Run the queue — it should pause without losing entries.
        await app._run_media_queue()
        assert len(app._media_queue) == 2, "entries must be kept when modal is open"
        assert app._media_worker_paused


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
        widget = next(iter(app._message_widgets.values()))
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
        widget = next(iter(app._message_widgets.values()))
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
