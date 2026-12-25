"""Painted-terminal regressions for cached and server history insertion."""

from __future__ import annotations

import asyncio
import re
import shutil
import time
from pathlib import Path

import pytest
from PIL import Image as PILImage
from rich.cells import cell_len
from rich.console import Console
from rich.control import ControlType
from textual import events
from textual._compositor import CompositorUpdate
from textual.app import App as TextualApp
from textual.screen import ModalScreen
from textual.widgets import Static

from m_tui.app import ConversationView, MessengerApp
from m_tui.models import Conversation, HistoryResult, Message


class _Backend:
    def __init__(self, root: Path, *, photos: bool) -> None:
        self.photos = photos
        self.rows = [self._message(index) for index in range(300)]
        self.pages_left = 2
        self.pages_loaded = 0
        self.history_calls = 0
        for index, size in enumerate(((120, 90), (90, 120), (160, 90))):
            PILImage.new("RGB", size, (index * 40, 80, 120)).save(
                root / f"photo-{index}.jpg"
            )
        self.root = root

    def _message(self, index: int) -> Message:
        photo = self.photos and index % 3 == 0
        return Message(
            sender="Synthetic",
            text=f"msg{index}",
            id=str(index),
            attachment_id=f"attachment-{index}" if photo else "",
            attachment_kind="image" if photo else "",
            timestamp_ms=10**12 + index * 10**6,
        )

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def conversations(self) -> list[Conversation]:
        return [Conversation("thread", "Synthetic", "")]

    async def messages(self, thread_id: str) -> list[Message]:
        return list(self.rows)

    async def download(self, thread_id: str, attachment_id: str, path: str) -> None:
        index = int(attachment_id.rsplit("-", 1)[1])
        await asyncio.sleep(0)
        shutil.copyfile(self.root / f"photo-{index % 3}.jpg", path)

    async def load_history(self, thread_id: str) -> HistoryResult:
        self.history_calls += 1
        await asyncio.sleep(0)
        if not self.pages_left:
            return HistoryResult("end")
        self.pages_left -= 1
        self.pages_loaded += 1
        oldest = int(self.rows[0].id)
        older = [self._message(index) for index in range(oldest - 20, oldest)]
        self.rows = older + self.rows
        return HistoryResult("loaded", len(older))


class _Grid:
    """Character grid updated only by updates that reach post_display_hook."""

    def __init__(self, app: MessengerApp) -> None:
        self.app = app
        self.width, self.height = app.size
        self.cells = [[" "] * self.width for _ in range(self.height)]
        self.x = 0
        self.y = 0
        self.console = Console(
            width=self.width,
            height=self.height,
            force_terminal=True,
            color_system="truecolor",
            legacy_windows=False,
        )

    def initialize(self) -> None:
        for y, strip in enumerate(self.app.screen._compositor.render_strips()):
            if y >= self.height:
                break
            x = 0
            for char in strip.text:
                if x < self.width:
                    self.cells[y][x] = char
                x += max(1, cell_len(char))

    def apply(self, renderable: CompositorUpdate) -> None:
        for segment in self.console.render(renderable):
            if segment.control:
                for control in segment.control:
                    kind, *args = control
                    if kind == ControlType.CURSOR_MOVE_TO:
                        self.x, self.y = args
                    elif kind == ControlType.CURSOR_FORWARD:
                        self.x += args[0]
                    elif kind == ControlType.CURSOR_BACKWARD:
                        self.x -= args[0]
                    elif kind == ControlType.CURSOR_UP:
                        self.y -= args[0]
                    elif kind == ControlType.CURSOR_DOWN:
                        self.y += args[0]
                    elif kind == ControlType.CARRIAGE_RETURN:
                        self.x = 0
                    elif kind == ControlType.HOME:
                        self.x = self.y = 0
                    elif kind == ControlType.CLEAR:
                        self.cells = [[" "] * self.width for _ in range(self.height)]
                continue
            for char in segment.text:
                if char == "\n":
                    self.y += 1
                    self.x = 0
                elif char == "\r":
                    self.x = 0
                elif char == "\x1b":
                    continue
                else:
                    width = cell_len(char)
                    if width == 0:
                        if 0 <= self.y < self.height and 0 < self.x < self.width:
                            self.cells[self.y][self.x - 1] += char
                        continue
                    if 0 <= self.y < self.height and 0 <= self.x < self.width:
                        self.cells[self.y][self.x] = char
                    self.x += width

    def top_message(self) -> int | None:
        text = "\n".join("".join(row) for row in self.cells)
        ids = [int(value) for value in re.findall(r"msg(-?\d+)", text)]
        return min(ids) if ids else None


async def _until(pilot, predicate, timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause(0.01)
            await asyncio.sleep(0.005)


@pytest.mark.parametrize("photos", [False, True])
async def test_no_flash_across_cached_growths_and_server_pages(
    tmp_path, photos: bool
) -> None:
    backend = _Backend(tmp_path, photos=photos)
    app = MessengerApp(backend, demo=True, inline_audio_output="null")
    app.AUTO_REFRESH_SECONDS = 60.0
    async with app.run_test(size=(125, 65)) as pilot:
        await pilot.pause(0.1)
        await app._open_conversation("thread")
        await _until(pilot, lambda: app._conversation_state.rendered_thread_id == "thread")
        await pilot.pause(0.2)
        view = app.query_one("#conversation", ConversationView)
        view.release_anchor()
        view.scroll_to(y=min(80, view.max_scroll_y), animate=False)
        await pilot.pause(0.1)

        grid = _Grid(app)
        grid.initialize()
        current: CompositorUpdate | None = None
        frames: list[int | None] = []
        recording = True
        original_display = app._display

        def display(screen, renderable):
            nonlocal current
            current = renderable
            return original_display(screen, renderable)

        def posted() -> None:
            if not recording or not isinstance(current, CompositorUpdate):
                return
            grid.apply(current)
            frames.append(grid.top_message())

        app._display = display
        app.post_display_hook = posted
        withheld_at_release: list[int] = []
        real_release = app._release_history_paints

        def recording_release(*args, **kwargs):
            withheld_at_release.extend(app._history_state.history_paint_withheld.values())
            return real_release(*args, **kwargs)

        app._release_history_paints = recording_release
        cached_growths = 0
        previous_start = app._history_state.message_window.start
        previous_calls = backend.history_calls
        for _ in range(40):
            if cached_growths >= 6 and backend.pages_loaded >= 2:
                break
            if app._history_state.message_window.start > 0:
                app._controllers.window_controller._schedule_window_extension("thread")
                await pilot.pause(0.08)
            else:
                app._controllers.history._trigger_history_load()
                await _until(
                    pilot,
                    lambda: backend.history_calls > previous_calls
                    and "thread" not in app._history_state.history_loading,
                )
            start = app._history_state.message_window.start
            if start < previous_start and backend.history_calls == previous_calls:
                cached_growths += 1
            previous_start = start
            previous_calls = backend.history_calls

        for _ in range(5):
            x, y = view.region.x + 5, view.region.y + 30
            widget, _ = app.screen.get_widget_at(x, y)
            app.screen._forward_event(
                events.MouseScrollUp(
                    widget, x, y, 0, -1, 0, False, False, False, x, y
                )
            )
            await pilot.pause(0.03)
        await pilot.pause(0.2)
        recording = False

    steps = [
        later - earlier
        for earlier, later in zip(frames, frames[1:])
        if earlier is not None and later is not None
    ]
    bad = [step for step in steps if abs(step) > 4]
    assert cached_growths >= 6
    assert backend.pages_loaded == 2
    assert len(frames) >= 10
    assert all(top is not None for top in frames)
    assert withheld_at_release
    assert max(withheld_at_release) <= app.HISTORY_PAINT_MAX_WITHHELD
    assert not bad, (photos, bad, frames)


class _Modal(ModalScreen):
    def compose(self):
        yield Static("synthetic modal")


def _full_grid(app: MessengerApp) -> _Grid:
    grid = _Grid(app)
    update = app.screen._compositor.render_update(
        full=True, screen_stack=app._background_screens
    )
    assert isinstance(update, CompositorUpdate)
    grid.apply(update)
    return grid


def _record_paints(app: MessengerApp, monkeypatch) -> list[CompositorUpdate]:
    paints: list[CompositorUpdate] = []
    real_display = TextualApp._display

    def counting_display(self, screen, renderable):
        if self is app and isinstance(renderable, CompositorUpdate):
            paints.append(renderable)
        return real_display(self, screen, renderable)

    monkeypatch.setattr(TextualApp, "_display", counting_display)
    return paints


async def _open_history_app(app: MessengerApp, pilot) -> ConversationView:
    await pilot.pause(0.1)
    await app._open_conversation("thread")
    await _until(pilot, lambda: app._conversation_state.rendered_thread_id == "thread")
    await pilot.pause(0.15)
    view = app.query_one("#conversation", ConversationView)
    view.release_anchor()
    view.scroll_to(y=min(80, view.max_scroll_y), animate=False)
    await pilot.pause(0.1)
    return view


def _force_inconsistent_gate(app: MessengerApp, monkeypatch) -> None:
    monkeypatch.setattr(app, "_history_paint_consistent", lambda thread_id: False)
    monkeypatch.setattr(
        app, "_history_paint_hold_unreachable", lambda thread_id: False
    )
    app._controllers.history_paint._mark_history_paint_pending("thread")


async def test_history_gate_opens_when_dialog_is_pushed(tmp_path, monkeypatch) -> None:
    app = MessengerApp(_Backend(tmp_path, photos=False), demo=True)
    app.AUTO_REFRESH_SECONDS = 60.0
    async with app.run_test(size=(125, 65)) as pilot:
        await _open_history_app(app, pilot)
        _force_inconsistent_gate(app, monkeypatch)
        paints = _record_paints(app, monkeypatch)
        await app.push_screen(_Modal())
        await pilot.pause(0.1)
        assert len(app._screen_stack) > 1
        assert paints
        assert not app._history_state.history_paint_pending


async def test_history_gate_opens_after_thread_switch(tmp_path, monkeypatch) -> None:
    backend = _Backend(tmp_path, photos=False)

    async def conversations():
        return [
            Conversation("thread", "Synthetic", ""),
            Conversation("other", "Synthetic", ""),
        ]

    monkeypatch.setattr(backend, "conversations", conversations)
    app = MessengerApp(backend, demo=True)
    app.AUTO_REFRESH_SECONDS = 60.0
    async with app.run_test(size=(125, 65)) as pilot:
        await _open_history_app(app, pilot)
        _force_inconsistent_gate(app, monkeypatch)
        paints = _record_paints(app, monkeypatch)
        await app._open_conversation("other")
        await _until(pilot, lambda: app._conversation_state.rendered_thread_id == "other")
        await pilot.pause(0.1)
        assert paints
        assert not app._history_state.history_paint_pending


async def test_history_gate_opens_when_hold_widget_was_removed(
    tmp_path, monkeypatch
) -> None:
    app = MessengerApp(_Backend(tmp_path, photos=False), demo=True)
    app.AUTO_REFRESH_SECONDS = 60.0
    async with app.run_test(size=(125, 65)) as pilot:
        await _open_history_app(app, pilot)
        app._history_state.history_hold["thread"] = (("missing", "", 0), 0)
        app._controllers.history_paint._mark_history_paint_pending("thread")
        paints = _record_paints(app, monkeypatch)
        await pilot.pause(0.1)
        assert paints
        assert not app._history_state.history_paint_pending
        assert "thread" not in app._history_state.history_hold


@pytest.mark.parametrize("row_offset", [100_000, -100_000])
async def test_history_gate_opens_for_clamped_hold_row(
    tmp_path, monkeypatch, row_offset: int
) -> None:
    app = MessengerApp(_Backend(tmp_path, photos=False), demo=True)
    app.AUTO_REFRESH_SECONDS = 60.0
    async with app.run_test(size=(125, 65)) as pilot:
        await _open_history_app(app, pilot)
        key = next(iter(app._resources._message_widgets))
        app._history_state.history_hold["thread"] = (key, row_offset)
        app._controllers.history_paint._mark_history_paint_pending("thread")
        paints = _record_paints(app, monkeypatch)
        await pilot.pause(0.1)
        assert paints
        assert not app._history_state.history_paint_pending


async def test_history_gate_hard_bound_and_scheduled_continuation(
    tmp_path, monkeypatch
) -> None:
    app = MessengerApp(_Backend(tmp_path, photos=False), demo=True)
    app.AUTO_REFRESH_SECONDS = 60.0
    async with app.run_test(size=(125, 65)) as pilot:
        await _open_history_app(app, pilot)
        _force_inconsistent_gate(app, monkeypatch)
        paints = _record_paints(app, monkeypatch)
        update = app.screen._compositor.render_update(
            full=True, screen_stack=app._background_screens
        )
        assert isinstance(update, CompositorUpdate)

        app._display(app.screen, update)
        assert app._history_state.history_paint_withheld["thread"] == 1
        assert "thread" in app._history_state.history_paint_scheduled
        assert "thread" in app._resources._history_paint_timers
        assert not paints
        app._display(app.screen, update)
        assert app._history_state.history_paint_withheld["thread"] == 2
        assert not paints
        app._display(app.screen, update)
        assert len(paints) == 1
        assert not app._history_state.history_paint_pending

        _force_inconsistent_gate(app, monkeypatch)
        app._history_state.history_paint_started["thread"] = (
            time.monotonic() - app.HISTORY_PAINT_MAX_SECONDS - 1
        )
        app._display(app.screen, update)
        assert len(paints) == 2
        assert not app._history_state.history_paint_pending


async def test_withheld_composer_and_status_reach_final_painted_grid(
    tmp_path, monkeypatch
) -> None:
    backend = _Backend(tmp_path, photos=False)
    app = MessengerApp(backend, demo=True)
    app.AUTO_REFRESH_SECONDS = 60.0
    async with app.run_test(size=(125, 65)) as pilot:
        await _open_history_app(app, pilot)
        painted = _full_grid(app)
        attempted = _full_grid(app)
        current: CompositorUpdate | None = None
        recording = True
        original_display = app._display

        def display(screen, renderable):
            nonlocal current
            current = renderable
            if recording and isinstance(renderable, CompositorUpdate):
                attempted.apply(renderable)
            return original_display(screen, renderable)

        def posted() -> None:
            if recording and isinstance(current, CompositorUpdate):
                painted.apply(current)

        app._display = display
        app.post_display_hook = posted
        app.HISTORY_PAINT_MAX_WITHHELD = 1_000
        app.HISTORY_PAINT_MAX_SECONDS = 60.0
        _force_inconsistent_gate(app, monkeypatch)
        ensure = next(
            key
            for _message, key, _index, _album_size in app._compute_widget_keys(
                app._current_messages
            )
            if key not in app._resources._message_widgets
        )
        app.query_one("#composer").value = "draft-withheld"
        app._set_status("STATUS-WITHHELD", priority=99, force=True)
        assert app._controllers.window_controller._schedule_window_extension("thread", ensure=ensure)
        await _until(
            pilot,
            lambda: app._history_state.history_paint_withheld.get("thread", 0) >= 1
            and ensure in app._resources._message_widgets,
        )

        def both_updates_attempted() -> bool:
            text = "\n".join("".join(row) for row in attempted.cells)
            return "draft-withheld" in text and "STATUS-WITHHELD" in text

        await _until(pilot, both_updates_attempted)
        attempted_text = "\n".join("".join(row) for row in attempted.cells)
        painted_text = "\n".join("".join(row) for row in painted.cells)
        assert "draft-withheld" in attempted_text
        assert "STATUS-WITHHELD" in attempted_text
        assert "draft-withheld" not in painted_text
        assert "STATUS-WITHHELD" not in painted_text

        monkeypatch.setattr(app, "_history_paint_consistent", lambda thread_id: True)
        app.screen.refresh()
        await _until(pilot, lambda: not app._history_state.history_paint_pending)
        await pilot.pause(0.1)
        recording = False
        fresh = _full_grid(app)
        assert painted.cells == fresh.cells
