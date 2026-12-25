"""Mouse interaction tests: double-click enlarge, seek-bar drags, click-outside.

Uses real pilot mouse events (click with times=2, mouse_down/hover/mouse_up
for drags) against generated media and a fake backend.  Audio output is null
(conftest sets M_TUI_INLINE_AUDIO_OUTPUT=null); nothing audible plays.
"""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from PIL import Image as PILImage
from textual.widget import Widget
from textual.widgets import Input, Static

from m_tui.app import ConversationView, MessageWidget, MessengerApp
from m_tui.media import media_cache_key
from m_tui.media_viewer import MediaViewer
from m_tui.models import Conversation, Message
from m_tui.seek_bar import SeekBar

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None
    or shutil.which("ffprobe") is None
    or shutil.which("mpv") is None,
    reason="ffmpeg/ffprobe/mpv not installed",
)


def _run_media(args: list[str]) -> None:
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    subprocess.run(args, check=True, capture_output=True, timeout=120, env=env)


@pytest.fixture(scope="module")
def media_files(tmp_path_factory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("mouse-media")
    photo = root / "photo.png"
    img = PILImage.new("RGB", (48, 36), (200, 100, 50))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    photo.write_bytes(buf.getvalue())
    voice = root / "voice.opus"
    _run_media([
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
        "sine=frequency=440:duration=12", "-c:a", "libopus", str(voice),
    ])
    clip = root / "clip.mp4"
    _run_media([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=duration=6:size=320x240:rate=15",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", str(clip),
    ])
    gif = root / "anim.gif"
    _run_media([
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
        "testsrc2=duration=1:size=64x48:rate=10", "-loop", "0", str(gif),
    ])
    return {"photo": photo, "voice": voice, "clip": clip, "gif": gif}


class _Backend:
    def __init__(self, messages: list[Message], attachments: dict[str, Path]) -> None:
        self.message_data = {"t1": list(messages), "t2": [Message("Bob", "other", id="other")]}
        self.attachments = attachments
        self.downloads: list[str] = []

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def conversations(self) -> list[Conversation]:
        return [Conversation("t1", "One", ""), Conversation("t2", "Two", "")]

    async def messages(self, thread_id: str) -> list[Message]:
        return list(self.message_data.get(thread_id, []))

    async def download(self, thread_id: str, attachment_id: str, path: str) -> None:
        self.downloads.append(attachment_id)
        shutil.copyfile(self.attachments[attachment_id], path)

    async def send(self, thread_id: str, text: str) -> None:
        pass

    async def reply(self, thread_id: str, message_id: str, text: str) -> None:
        pass

    async def react(self, thread_id: str, message_id: str, emoji: str) -> None:
        pass

    async def unsend(self, thread_id: str, message_id: str) -> None:
        pass

    async def send_attachment(self, thread_id: str, path: str, *, image: bool) -> None:
        pass


def _message(message_id: str, attachment_id: str, path: Path, *, kind: str) -> Message:
    return Message(
        sender="Ann",
        text=f"Shared a file: {path.name}",
        id=message_id,
        attachment_id=attachment_id,
        attachment_kind=kind,
        attachment_size=path.stat().st_size,
    )


def _text(message_id: str, text: str) -> Message:
    return Message(sender="Ann", text=text, id=message_id)


def _app(backend: _Backend) -> MessengerApp:
    app = MessengerApp(backend, demo=True, inline_audio_output="null")
    app.AUTO_REFRESH_SECONDS = 60.0
    return app


async def _until(pilot, predicate, timeout: float = 10.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause(0.05)
            await asyncio.sleep(0.01)


async def _open(app: MessengerApp, pilot, attachment_id: str, thread: str = "t1") -> str:
    await pilot.pause(0.1)
    await app._open_conversation(thread)
    key = media_cache_key(thread, attachment_id)
    await _until(pilot, lambda: key in app._media_state.media_ready)
    await pilot.pause(0.15)
    return key


def _widget(app: MessengerApp, message_id: str, attachment_id: str) -> MessageWidget:
    return app._resources._message_widgets[(message_id, attachment_id, 0)]


def _select(app: MessengerApp, message_id: str, thread: str = "t1") -> None:
    app._selection_state.message_cursor_thread_id = thread
    app._selection_state.message_cursor_id = message_id
    app.query_one("#conversation", ConversationView).focus()
    app._controllers.messages._refresh_message_render(force=True)


def _view(app: MessengerApp) -> ConversationView:
    return app.query_one("#conversation", ConversationView)


def _bar_columns(bar: SeekBar) -> tuple[int, int]:
    """(bar_start, bar_width) as computed for the current row width."""
    bar.render()
    assert bar._bar_width > 0
    return bar._bar_start, bar._bar_width


def _media_children() -> list[int]:
    """PIDs of direct mpv/ffmpeg/ffprobe children of this process."""
    mine = str(os.getpid())
    found: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
            comm = (entry / "comm").read_text().strip()
        except OSError:
            continue
        if comm not in {"mpv", "ffmpeg", "ffprobe"}:
            continue
        # field 4 (1-based) is ppid; comm may contain spaces/parens, so split
        # after the last ')'.)
        rest = stat[stat.rindex(")") + 2 :].split()
        if rest and rest[1] == mine:
            found.append(int(entry.name))
    return found


# -- photos: single click selects, double click enlarges ----------------------


async def test_single_click_selects_only_double_click_enlarges(media_files) -> None:
    path = media_files["photo"]
    backend = _Backend([_message("p1", "photo", path, kind="image")], {"photo": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot, "photo")
        widget = _widget(app, "p1", "photo")
        image = widget._image_widget
        assert image is not None and image.is_mounted
        view = _view(app)
        scroll_before = view.scroll_offset
        height_before = widget.region.height
        app.query_one("#composer", Input).value = "draft keep me"

        # Single click: selection only, no viewer, no scroll, no resize.
        await pilot.click(image, offset=(2, 2))
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "p1"
        assert not isinstance(app.screen, MediaViewer)
        assert view.scroll_offset == scroll_before
        assert widget.region.height == height_before

        # Double click: MediaViewer for exactly this item.
        await pilot.click(image, offset=(2, 2), times=2)
        await _until(pilot, lambda: isinstance(app.screen, MediaViewer))
        assert app._selection_state.message_cursor_id == "p1"
        assert view.scroll_offset == scroll_before
        assert widget.region.height == height_before

        # Escape closes; selection, scroll, focus and draft are untouched.
        await pilot.press("escape")
        await _until(pilot, lambda: not isinstance(app.screen, MediaViewer))
        await pilot.pause(0.1)
        assert app._selection_state.message_cursor_id == "p1"
        assert view.scroll_offset == scroll_before
        assert app.query_one("#composer", Input).value == "draft keep me"
        assert app.focused is view


async def test_double_click_on_sender_line_does_not_enlarge(media_files) -> None:
    path = media_files["photo"]
    backend = _Backend([_message("p1", "photo", path, kind="image")], {"photo": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot, "photo")
        widget = _widget(app, "p1", "photo")
        view = _view(app)
        sender = next(
            sub
            for sub in widget.children
            if isinstance(sub, Static) and sub.content.plain == "Ann"
        )
        # The view starts pinned at its end, where the sender line sits under
        # the top border; bring the top of the conversation into view first.
        view.release_anchor()
        view.scroll_to(y=0, animate=False)
        await _until(pilot, lambda: view.scroll_offset.y == 0)
        await pilot.pause(0.2)
        content = view.content_region
        region = sender.region
        assert region.width > 0 and region.height > 0, (region, content)
        assert region.x >= content.x and region.right <= content.right, (
            region,
            content,
        )
        assert region.y >= content.y and region.bottom <= content.bottom, (
            region,
            content,
        )
        await pilot.click(sender, offset=(1, 0), times=2)
        await pilot.pause(0.3)
        assert app._selection_state.message_cursor_id == "p1"
        assert not isinstance(app.screen, MediaViewer)


async def test_double_click_photo_in_narrow_terminal(media_files) -> None:
    path = media_files["photo"]
    backend = _Backend([_message("p1", "photo", path, kind="image")], {"photo": path})
    app = _app(backend)
    async with app.run_test(size=(70, 24)) as pilot:
        await _open(app, pilot, "photo")
        widget = _widget(app, "p1", "photo")
        image = widget._image_widget
        view = _view(app)
        # Click the visible part of the poster: the intersection of the
        # image region and the view's content region.
        region = image.region
        content = view.content_region
        left = max(region.x, content.x)
        top = max(region.y, content.y)
        right = min(region.right, content.right)
        bottom = min(region.bottom, content.bottom)
        assert right > left and bottom > top, (region, content)
        x = left + (right - left) // 2
        y = top + (bottom - top) // 2
        hit, _hit_region = app.screen.get_widget_at(x, y)
        assert hit is image, (hit, x, y, region, content)
        await pilot.click(offset=(x, y), times=2)
        await _until(pilot, lambda: isinstance(app.screen, MediaViewer))
        await pilot.press("q")
        await _until(pilot, lambda: not isinstance(app.screen, MediaViewer))
        assert app._selection_state.message_cursor_id == "p1"


# -- audio: label double-click plays, icon pauses, drag seeks -----------------


async def _start_audio_by_double_click(app, pilot, message_id: str, attachment_id: str):
    widget = _widget(app, message_id, attachment_id)
    hint = widget._hint_widget
    assert hint is not None and hint.display
    await pilot.click(hint, offset=(1, 0), times=2)
    await _until(pilot, lambda: app._resources._audio_player is not None)
    await pilot.pause(0.2)
    return widget


async def test_audio_double_click_label_plays_bar_keeps_row_height(media_files) -> None:
    path = media_files["voice"]
    backend = _Backend([_message("a1", "voice", path, kind="audio")], {"voice": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot, "voice")
        await _until(pilot, lambda: media_cache_key("t1", "voice") in app._media_state.media_duration)
        widget = _widget(app, "a1", "voice")
        hint = widget._hint_widget
        view = _view(app)
        scroll_before = view.scroll_offset
        region_before = widget.region
        height_before = widget.region.height

        # Single click on the label selects only; nothing plays.  Selection
        # adds the left accent border, so the hint shifts one column right
        # while the row keeps its y and height.
        await pilot.click(hint, offset=(1, 0))
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "a1"
        assert app._resources._audio_player is None
        assert widget.region.y == region_before.y
        assert widget.region.height == height_before
        hint_region = hint.region

        # Double click plays; the SeekBar replaces the text in the same row.
        await pilot.click(hint, offset=(1, 0), times=2)
        await _until(pilot, lambda: app._resources._audio_player is not None)
        await pilot.pause(0.3)
        assert widget._seek_bar_visible
        bar = widget._seek_bar
        assert bar is not None
        assert widget.region.y == region_before.y
        assert widget.region.height == height_before
        assert bar.region == hint_region
        assert view.scroll_offset == scroll_before
        row = bar.render().plain
        assert "0:12" in row
        assert "⏸" in row  # playing icon

        # Double-clicking the seek bar itself opens nothing new.
        await pilot.click(bar, offset=(bar.region.width - 2, 0), times=2)
        await pilot.pause(0.3)
        assert not isinstance(app.screen, MediaViewer)
        assert app._resources._audio_player is not None and not app._resources._audio_player.stopped


async def test_audio_icon_toggles_pause_and_drag_seeks(media_files) -> None:
    path = media_files["voice"]
    backend = _Backend([_message("a1", "voice", path, kind="audio")], {"voice": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot, "voice")
        await _until(pilot, lambda: media_cache_key("t1", "voice") in app._media_state.media_duration)
        widget = await _start_audio_by_double_click(app, pilot, "a1", "voice")
        player = app._resources._audio_player
        bar = widget._seek_bar
        assert bar is not None and widget._seek_bar_visible
        view = _view(app)
        scroll_before = view.scroll_offset
        height_before = widget.region.height

        # Icon click pauses; no repaint timer while paused.
        await pilot.click(bar, offset=(0, 0))
        await _until(pilot, lambda: player.paused)
        assert "▶" in bar.render().plain
        refreshes = {"n": 0}
        original = SeekBar.refresh

        def counting(self, *args, **kwargs):
            refreshes["n"] += 1
            return original(self, *args, **kwargs)

        SeekBar.refresh = counting
        try:
            await pilot.pause(0.5)
        finally:
            SeekBar.refresh = original
        assert refreshes["n"] == 0

        # Icon click resumes.
        await pilot.click(bar, offset=(0, 0))
        await _until(pilot, lambda: not player.paused)

        # Drag from ~25% to ~75% of the bar seeks the real player.
        bar_start, bar_width = _bar_columns(bar)
        x0 = bar_start + max(1, bar_width // 4)
        x1 = bar_start + max(2, (3 * bar_width) // 4)
        duration = player.duration
        await pilot.mouse_down(bar, offset=(x0, 0))
        assert bar.dragging
        await pilot.hover(bar, offset=(x1, 0))
        await pilot.mouse_up(bar, offset=(x1, 0))
        expected = ((x1 - bar_start) + 0.5) / bar_width * duration
        await _until(pilot, lambda: abs(player.position() - expected) < 1.5, timeout=4.0)
        assert not bar.dragging
        assert view.scroll_offset == scroll_before
        assert widget.region.height == height_before
        assert app._selection_state.message_cursor_id == "a1"


async def test_audio_playback_repaints_only_its_row_without_layout(
    media_files, monkeypatch
) -> None:
    path = media_files["voice"]
    backend = _Backend([_message("a1", "voice", path, kind="audio")], {"voice": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot, "voice")
        await _until(pilot, lambda: media_cache_key("t1", "voice") in app._media_state.media_duration)
        widget = await _start_audio_by_double_click(app, pilot, "a1", "voice")
        bar = widget._seek_bar
        assert bar is not None

        layouts = {"n": 0}
        repaints = {"n": 0}
        syncs = {"n": 0}
        original_refresh = Widget.refresh
        original_bar_refresh = SeekBar.refresh
        original_update_state = SeekBar.update_state

        def counting_refresh(self, *args, **kwargs):
            if kwargs.get("layout") or kwargs.get("recompose"):
                layouts["n"] += 1
            return original_refresh(self, *args, **kwargs)

        def counting_bar_refresh(self, *args, **kwargs):
            repaints["n"] += 1
            return original_bar_refresh(self, *args, **kwargs)

        def counting_update_state(self, *args, **kwargs):
            syncs["n"] += 1
            return original_update_state(self, *args, **kwargs)

        monkeypatch.setattr(Widget, "refresh", counting_refresh)
        monkeypatch.setattr(SeekBar, "refresh", counting_bar_refresh)
        monkeypatch.setattr(SeekBar, "update_state", counting_update_state)

        # State syncs about 10 times per second while playing; only the row
        # repaints (and only when its text changes); no screen layout.
        await pilot.pause(1.0)
        assert 6 <= syncs["n"] <= 15, syncs
        assert repaints["n"] >= 1, repaints
        assert layouts["n"] == 0, layouts

        # Paused: no timer, no syncs, no repaints at all.
        await pilot.click(bar, offset=(0, 0))
        await _until(pilot, lambda: app._resources._audio_player.paused)
        syncs["n"] = 0
        repaints["n"] = 0
        layouts["n"] = 0
        await pilot.pause(0.5)
        assert syncs["n"] == 0
        assert repaints["n"] == 0
        assert layouts["n"] == 0


async def test_new_message_during_drag_keeps_drag_and_bar_position(media_files) -> None:
    path = media_files["voice"]
    messages = [_text(f"before{i}", f"before {i}") for i in range(10)]
    messages.append(_message("a1", "voice", path, kind="audio"))
    messages.extend(_text(f"after{i}", f"after {i}") for i in range(20))
    backend = _Backend(messages, {"voice": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot, "voice")
        await _until(pilot, lambda: media_cache_key("t1", "voice") in app._media_state.media_duration)
        widget = _widget(app, "a1", "voice")
        view = _view(app)
        # Park the view with the audio row in the middle of the viewport,
        # away from the end, so an appended message cannot shift it.
        view.release_anchor()
        target = max(
            0,
            app._view_region(widget).y - view.content_region.height // 2,
        )

        def parked() -> bool:
            # A scroll-to-end queued while the chat opened may still land late.
            if abs(view.scroll_offset.y - target) <= 1:
                return True
            view.release_anchor()
            view.scroll_to(y=target, animate=False)
            return False

        await _until(pilot, parked)
        await pilot.pause(0.3)
        assert view.scroll_offset.y < view.max_scroll_y
        hint = widget._hint_widget
        assert hint is not None and hint.display
        content = view.content_region
        hint_region = hint.region
        assert hint_region.y >= content.y and hint_region.bottom <= content.bottom, (
            hint_region,
            content,
        )

        widget = await _start_audio_by_double_click(app, pilot, "a1", "voice")
        player = app._resources._audio_player
        bar = widget._seek_bar
        assert bar is not None and widget._seek_bar_visible
        region_before = bar.region
        assert (
            region_before.x >= content.x
            and region_before.right <= content.right
            and region_before.y >= content.y
            and region_before.bottom <= content.bottom
        ), (region_before, content)

        bar_start, bar_width = _bar_columns(bar)
        x0 = bar_start + max(1, bar_width // 4)
        x1 = bar_start + max(2, (3 * bar_width) // 4)
        widget_region_before = widget.region
        scroll_before = view.scroll_offset
        await pilot.mouse_down(bar, offset=(x0, 0))
        assert bar.dragging

        # A new message arrives mid-drag through the auto-refresh path.
        backend.message_data["t1"].append(_text("new1", "fresh message"))
        await app._controllers.refresh._refresh_all()
        await pilot.pause(0.3)

        assert bar.dragging
        assert bar.region == region_before
        assert widget.region == widget_region_before
        assert view.scroll_offset == scroll_before

        await pilot.hover(bar, offset=(x1, 0))
        await pilot.mouse_up(bar, offset=(x1, 0))
        expected = ((x1 - bar_start) + 0.5) / bar_width * player.duration
        await _until(pilot, lambda: abs(player.position() - expected) < 1.5, timeout=4.0)


# -- inline video: seek bar replaces the hint, GIFs keep text ------------------


async def test_inline_video_seek_bar_replaces_hint_and_drag_seeks(media_files) -> None:
    path = media_files["clip"]
    backend = _Backend([_message("v1", "clip", path, kind="video")], {"clip": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot, "clip")
        await _until(
            pilot, lambda: media_cache_key("t1", "clip") in app._media_state.media_poster_images
        )
        widget = _widget(app, "v1", "clip")
        view = _view(app)
        _select(app, "v1")
        await pilot.pause(0.2)
        height_before = widget.region.height
        scroll_before = view.scroll_offset
        hint_text_before = widget._hint_widget.content.plain

        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        await pilot.pause(0.3)
        player = app._inline_player
        assert widget._seek_bar_visible
        bar = widget._seek_bar
        assert bar is not None
        assert widget.region.height == height_before
        assert view.scroll_offset == scroll_before

        # Drag works although the video surface repaints underneath.
        bar_start, bar_width = _bar_columns(bar)
        x0 = bar_start + max(1, bar_width // 4)
        x1 = bar_start + max(2, (3 * bar_width) // 4)
        await pilot.mouse_down(bar, offset=(x0, 0))
        assert bar.dragging
        await pilot.hover(bar, offset=(x1, 0))
        await pilot.pause(0.2)
        assert bar.dragging
        await pilot.mouse_up(bar, offset=(x1, 0))
        expected = ((x1 - bar_start) + 0.5) / bar_width * player.duration
        await _until(pilot, lambda: abs(player.position() - expected) < 1.5, timeout=4.0)

        # Stopping restores the normal hint row.
        await pilot.press("escape")
        await _until(pilot, lambda: app._inline_player is None or app._inline_player.stopped)
        await pilot.pause(0.2)
        assert not widget._seek_bar_visible
        assert widget._hint_widget.display
        assert widget._hint_widget.content.plain == hint_text_before
        assert widget.region.height == height_before


async def test_gif_keeps_text_hint_and_gets_no_seek_bar(media_files) -> None:
    path = media_files["gif"]
    backend = _Backend([_message("g1", "anim", path, kind="image")], {"anim": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot, "anim")
        await _until(
            pilot, lambda: media_cache_key("t1", "anim") in app._media_state.media_poster_images
        )
        widget = _widget(app, "g1", "anim")
        _select(app, "g1")
        await pilot.pause(0.2)
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        await pilot.pause(0.3)
        assert not widget._seek_bar_visible
        assert widget._hint_widget.display
        assert widget._hint_widget.content.plain.strip()
        await pilot.press("escape")
        await _until(pilot, lambda: app._inline_player is None or app._inline_player.stopped)


# -- video enlargement: position handoff, click-outside, quit ------------------


async def test_double_click_video_hands_over_position_and_resumes(media_files) -> None:
    path = media_files["clip"]
    backend = _Backend([_message("v1", "clip", path, kind="video")], {"clip": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot, "clip")
        await _until(
            pilot, lambda: media_cache_key("t1", "clip") in app._media_state.media_poster_images
        )
        widget = _widget(app, "v1", "clip")
        view = _view(app)
        _select(app, "v1")
        await pilot.pause(0.2)
        scroll_before = view.scroll_offset
        await pilot.press("o")
        await _until(pilot, lambda: app._inline_player is not None)
        player = app._inline_player
        await _until(pilot, lambda: player.position() > 0.5, timeout=5.0)
        position_before = player.position()
        surface = widget._inline_widget
        assert surface is not None and surface.is_mounted

        # Double click enlarges; the inline player is stopped first.
        await pilot.click(surface, offset=(2, 2), times=2)
        await _until(pilot, lambda: isinstance(app.screen, MediaViewer))
        viewer = app.screen
        assert app._inline_player is None or app._inline_player.stopped
        assert abs(viewer._start_position - position_before) < 1.5
        assert view.scroll_offset == scroll_before
        assert app._selection_state.message_cursor_id == "v1"

        # Closing resumes inline from the returned position.
        await pilot.press("q")
        await _until(pilot, lambda: not isinstance(app.screen, MediaViewer))
        await _until(pilot, lambda: app._inline_player is not None, timeout=5.0)
        resumed = app._inline_player
        await pilot.pause(0.3)
        assert not resumed.stopped
        assert resumed.position() >= position_before - 1.5
        assert view.scroll_offset == scroll_before
        assert app._selection_state.message_cursor_id == "v1"
        await pilot.press("escape")
        await _until(pilot, lambda: app._inline_player is None or app._inline_player.stopped)


async def test_click_outside_closes_viewer_without_side_effects(media_files) -> None:
    path = media_files["photo"]
    backend = _Backend([_message("p1", "photo", path, kind="image")], {"photo": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot, "photo")
        widget = _widget(app, "p1", "photo")
        view = _view(app)
        app.query_one("#composer", Input).value = "draft keep me"
        await pilot.click(widget._image_widget, offset=(2, 2), times=2)
        await _until(pilot, lambda: isinstance(app.screen, MediaViewer))
        scroll_before = view.scroll_offset

        # A click outside the viewer window closes it and nothing else.
        await pilot.click(offset=(1, 1))
        await _until(pilot, lambda: not isinstance(app.screen, MediaViewer))
        await pilot.pause(0.2)
        assert app._selection_state.message_cursor_id == "p1"
        assert view.scroll_offset == scroll_before
        assert app.query_one("#composer", Input).value == "draft keep me"


async def test_quit_with_viewer_open_is_fast_and_leaks_no_children(media_files) -> None:
    path = media_files["clip"]
    backend = _Backend([_message("v1", "clip", path, kind="video")], {"clip": path})
    app = _app(backend)
    assert _media_children() == []
    elapsed = None
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot, "clip")
        await _until(
            pilot, lambda: media_cache_key("t1", "clip") in app._media_state.media_poster_images
        )
        widget = _widget(app, "v1", "clip")
        await pilot.click(widget._image_widget, offset=(2, 2), times=2)
        await _until(pilot, lambda: isinstance(app.screen, MediaViewer))
        viewer = app.screen
        await _until(pilot, lambda: viewer._player is not None, timeout=5.0)
        await pilot.pause(0.5)  # let the viewer spawn its ffmpeg/mpv children
        assert _media_children() != []

        started = time.monotonic()
        await pilot.press("ctrl+q")
        async with asyncio.timeout(5):
            while not app._shutting_down and app.is_running:
                await asyncio.sleep(0.01)
        elapsed = time.monotonic() - started
    assert elapsed < 1.0, elapsed
    assert _media_children() == []


# -- real mouse gestures on inline players and viewer SeekBars -------------


def _visible_point(surface: Widget, view: ConversationView) -> tuple[int, int]:
    """A screen point inside both the surface and the view's content area."""
    region = surface.region
    content = view.content_region
    left = max(region.x, content.x)
    top = max(region.y, content.y)
    right = min(region.right, content.right)
    bottom = min(region.bottom, content.bottom)
    assert right > left and bottom > top, (region, content)
    return left + (right - left) // 2, top + (bottom - top) // 2


async def _start_inline_video(
    app: MessengerApp,
    pilot,
    *,
    message_id: str = "v1",
    attachment_id: str = "clip",
):
    await _open(app, pilot, attachment_id)
    key = media_cache_key("t1", attachment_id)
    await _until(pilot, lambda: key in app._media_state.media_poster_images)
    widget = _widget(app, message_id, attachment_id)
    _select(app, message_id)
    await pilot.pause(0.2)
    await pilot.press("o")
    await _until(pilot, lambda: app._inline_player is not None)
    await pilot.pause(0.3)
    player = app._inline_player
    assert player is not None and not player.stopped
    return widget, player


async def test_inline_video_single_click_on_seek_bar_seeks(media_files) -> None:
    path = media_files["clip"]
    backend = _Backend([_message("v1", "clip", path, kind="video")], {"clip": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        widget, player = await _start_inline_video(app, pilot)
        bar = widget._seek_bar
        assert bar is not None and widget._seek_bar_visible
        bar_start, bar_width = _bar_columns(bar)
        x = bar_start + (3 * bar_width) // 4
        expected = bar._position_for_x(x)

        # A plain press + release on the bar (no drag) seeks there.
        await pilot.click(bar, offset=(x, 0))
        await pilot.pause(0.05)
        assert not bar.dragging
        await _until(
            pilot, lambda: abs(player.position() - expected) < 1.5, timeout=4.0
        )
        assert abs(player.position() - expected) < 1.5

        await pilot.press("escape")
        await _until(
            pilot, lambda: app._inline_player is None or app._inline_player.stopped
        )


@pytest.mark.parametrize("inline_first", [False, True])
async def test_double_click_gif_opens_viewer_without_seek_bar_and_click_outside_closes(
    media_files, inline_first
) -> None:
    path = media_files["gif"]
    backend = _Backend([_message("g1", "anim", path, kind="image")], {"anim": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot, "anim")
        await _until(
            pilot, lambda: media_cache_key("t1", "anim") in app._media_state.media_poster_images
        )
        widget = _widget(app, "g1", "anim")
        view = _view(app)
        if inline_first:
            _select(app, "g1")
            await pilot.pause(0.2)
            await pilot.press("o")
            await _until(pilot, lambda: app._inline_player is not None)
            await pilot.pause(0.3)
            assert app._inline_player is not None
            assert app._inline_player.loop
            assert not widget._seek_bar_visible
            surface = widget._inline_widget
        else:
            surface = widget._image_widget
        assert surface is not None and surface.is_mounted
        x, y = _visible_point(surface, view)
        hit, _hit_region = app.screen.get_widget_at(x, y)
        assert hit is surface, (hit, x, y)

        await pilot.click(offset=(x, y), times=2)
        await _until(pilot, lambda: isinstance(app.screen, MediaViewer))
        viewer = app.screen
        assert viewer._kind == "gif"
        assert not list(viewer.query(SeekBar))

        await pilot.click(offset=(1, 1))
        await _until(pilot, lambda: not isinstance(app.screen, MediaViewer))
        await pilot.pause(0.2)
        if inline_first:
            await pilot.press("escape")
            await _until(
                pilot,
                lambda: app._inline_player is None or app._inline_player.stopped,
            )


async def test_viewer_seek_bar_drag_then_click_outside_resumes_inline(
    media_files,
) -> None:
    path = media_files["clip"]
    backend = _Backend([_message("v1", "clip", path, kind="video")], {"clip": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        widget, inline = await _start_inline_video(app, pilot)
        view = _view(app)
        scroll_before = view.scroll_offset
        await _until(pilot, lambda: inline.position() > 0.5, timeout=5.0)
        surface = widget._inline_widget
        assert surface is not None and surface.is_mounted
        x, y = _visible_point(surface, view)
        hit, _hit_region = app.screen.get_widget_at(x, y)
        assert hit is surface, (hit, x, y)

        await pilot.click(offset=(x, y), times=2)
        await _until(pilot, lambda: isinstance(app.screen, MediaViewer))
        viewer = app.screen
        await _until(pilot, lambda: viewer._player is not None, timeout=5.0)
        viewer_player = viewer._player
        assert viewer_player is not None and not viewer_player.paused

        # A fresh press inside the viewer ends its opening-gesture guard.
        hint = viewer.query_one("#viewer-hint", Static)
        await pilot.click(offset=(hint.region.x + 1, hint.region.y))
        await pilot.pause(0.1)
        assert app.screen is viewer

        bar = viewer._seek_bar
        assert bar is not None
        bar_start, bar_width = _bar_columns(bar)
        x1 = bar_start + bar_width // 4
        x2 = bar_start + (3 * bar_width) // 4
        await pilot.mouse_down(bar, offset=(x1, 0))
        await pilot.pause(0.05)
        assert bar.dragging
        await pilot.hover(bar, offset=(x2, 0))
        await pilot.pause(0.2)
        assert bar.dragging
        await pilot.mouse_up(bar, offset=(x2, 0))
        await pilot.pause(0.2)
        assert not bar.dragging
        expected = bar._position_for_x(x2)
        await _until(
            pilot,
            lambda: abs(viewer_player.position() - expected) < 1.0,
            timeout=4.0,
        )

        # Clicking outside closes the viewer and resumes inline playback.
        await pilot.click(offset=(1, 1))
        await _until(pilot, lambda: not isinstance(app.screen, MediaViewer))
        await _until(
            pilot,
            lambda: app._inline_player is not None
            and app._inline_player is not inline,
            timeout=5.0,
        )
        resumed = app._inline_player
        assert resumed is not None and not resumed.stopped
        assert not resumed.paused
        await pilot.pause(0.2)
        assert abs(resumed.position() - expected) < 1.5
        assert view.scroll_offset == scroll_before
        assert app._selection_state.message_cursor_id == "v1"

        await pilot.press("escape")
        await _until(
            pilot, lambda: app._inline_player is None or app._inline_player.stopped
        )


async def test_paused_inline_video_viewer_and_inline_stay_paused_at_position(
    media_files,
) -> None:
    path = media_files["clip"]
    backend = _Backend([_message("v1", "clip", path, kind="video")], {"clip": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        widget, inline = await _start_inline_video(app, pilot)
        view = _view(app)
        await _until(pilot, lambda: inline.position() > 0.5, timeout=5.0)
        await pilot.press("o")
        await _until(pilot, lambda: inline.paused)
        await pilot.pause(0.15)
        paused_position = inline.position()
        assert paused_position > 0.4
        scroll_before = view.scroll_offset
        surface = widget._inline_widget
        assert surface is not None and surface.is_mounted
        x, y = _visible_point(surface, view)

        await pilot.click(offset=(x, y), times=2)
        await _until(pilot, lambda: isinstance(app.screen, MediaViewer))
        viewer = app.screen
        await _until(pilot, lambda: viewer._player is not None, timeout=5.0)
        assert viewer._player is not None and viewer._player.paused
        assert abs(viewer._player.position() - paused_position) <= 0.5

        await pilot.press("escape")
        await _until(pilot, lambda: not isinstance(app.screen, MediaViewer))
        await _until(
            pilot,
            lambda: app._inline_player is not None
            and app._inline_player is not inline,
            timeout=5.0,
        )
        resumed = app._inline_player
        assert resumed is not None and not resumed.stopped
        assert resumed.paused
        assert abs(resumed.position() - paused_position) <= 0.5
        assert view.scroll_offset == scroll_before
        assert app._selection_state.message_cursor_id == "v1"

        await pilot.press("escape")
        await _until(
            pilot, lambda: app._inline_player is None or app._inline_player.stopped
        )


async def test_click_inside_viewer_window_does_not_close(media_files) -> None:
    path = media_files["photo"]
    backend = _Backend([_message("p1", "photo", path, kind="image")], {"photo": path})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot, "photo")
        widget = _widget(app, "p1", "photo")
        view = _view(app)
        image = widget._image_widget
        assert image is not None and image.is_mounted
        x, y = _visible_point(image, view)
        await pilot.click(offset=(x, y), times=2)
        await _until(pilot, lambda: isinstance(app.screen, MediaViewer))
        viewer = app.screen
        hint = viewer.query_one("#viewer-hint", Static)
        assert hint.region.width > 0 and hint.region.height > 0

        await pilot.click(offset=(hint.region.x + 1, hint.region.y))
        await pilot.pause(0.2)
        assert app.screen is viewer
        await pilot.click(offset=(hint.region.x + 1, hint.region.y))
        await pilot.pause(0.2)
        assert app.screen is viewer

        await pilot.press("escape")
        await _until(pilot, lambda: not isinstance(app.screen, MediaViewer))
