"""Tests for the SeekBar widget: pure length function, drawing, mouse
drag/throttle/cancel, and no-layout-while-playing."""

from __future__ import annotations

import asyncio
import time

import pytest
from textual.app import App, ComposeResult
from textual.containers import Vertical
from textual.screen import Screen

from m_tui.seek_bar import (
    PauseToggled,
    SeekBar,
    SeekRequested,
    bar_columns,
    format_time,
)


# ----------------------------------------------------------------------
# Pure function: bar_columns
# ----------------------------------------------------------------------


class TestBarColumns:
    """Table-driven tests for the square-root bar length function."""

    def test_unknown_duration_no_bar(self) -> None:
        assert bar_columns(0, 50) == 0
        assert bar_columns(-1, 50) == 0
        assert bar_columns(0, 0) == 0

    def test_zero_available(self) -> None:
        assert bar_columns(30, 0) == 0

    def test_ten_minutes_or_more_full_width(self) -> None:
        assert bar_columns(600, 50) == 50
        assert bar_columns(601, 50) == 50
        assert bar_columns(3600, 80) == 80  # 1 hour
        assert bar_columns(99999, 30) == 30

    def test_short_media_sqrt_scale(self) -> None:
        import math

        # 5 seconds at width 100: round(100 * sqrt(5/600)) = round(9.12) = 9
        # but minimum is 12, so 12.
        assert bar_columns(5, 100) == 12
        # 30 seconds: round(100 * sqrt(30/600)) = round(22.36) = 22
        assert bar_columns(30, 100) == round(100 * math.sqrt(30 / 600))
        # 1 minute: round(100 * sqrt(60/600)) = round(31.62) = 32
        assert bar_columns(60, 100) == round(100 * math.sqrt(60 / 600))
        # 5 minutes: round(100 * sqrt(300/600)) = round(70.71) = 71
        assert bar_columns(300, 100) == round(100 * math.sqrt(300 / 600))

    def test_minimum_twelve(self) -> None:
        # Very short media still gets at least 12 columns when space allows.
        assert bar_columns(1, 100) == 12
        assert bar_columns(2, 100) == 12

    def test_narrow_widths(self) -> None:
        # When less than 12 columns are available, use what fits.
        assert bar_columns(5, 8) == 8
        assert bar_columns(5, 11) == 11
        assert bar_columns(5, 12) == 12
        assert bar_columns(300, 10) == 10
        assert bar_columns(300, 5) == 5

    def test_never_exceeds_available(self) -> None:
        for duration in (1, 5, 30, 60, 300, 599, 600, 3600):
            for available in (1, 5, 12, 20, 50, 100, 200):
                result = bar_columns(duration, available)
                assert 0 <= result <= available, (duration, available, result)

    def test_monotonic_in_duration(self) -> None:
        prev = 0
        for duration in (1, 5, 15, 30, 60, 120, 300, 600, 1200):
            current = bar_columns(duration, 100)
            assert current >= prev, (duration, prev, current)
            prev = current


class TestFormatTime:
    def test_seconds(self) -> None:
        assert format_time(0) == "0:00"
        assert format_time(5) == "0:05"
        assert format_time(65) == "1:05"
        assert format_time(599) == "9:59"

    def test_hours(self) -> None:
        assert format_time(3600) == "1:00:00"
        assert format_time(3661) == "1:01:01"
        assert format_time(36000) == "10:00:00"


# ----------------------------------------------------------------------
# Widget tests in a small test App
# ----------------------------------------------------------------------


class _SeekApp(App[None]):
    """Minimal app hosting one SeekBar, capturing posted messages."""

    CSS = "SeekBar { width: 100%; }"

    def __init__(self, width: int = 60) -> None:
        super().__init__()
        self._width = width
        self.seek_bar = SeekBar()
        self.requests: list[SeekRequested] = []
        self.pause_toggles = 0

    def compose(self) -> ComposeResult:
        yield self.seek_bar

    def on_mount(self) -> None:
        self.seek_bar.styles.width = self._width

    def on_seek_bar_seek_requested(self, message: SeekRequested) -> None:
        self.requests.append(message)

    def on_seek_bar_pause_toggled(self, message: PauseToggled) -> None:
        self.pause_toggles += 1


async def _until(pilot, predicate, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause(0.02)
            await asyncio.sleep(0.005)


class TestDrawing:
    """The rendered row at several widths."""

    async def test_draws_icon_bar_and_time(self) -> None:
        app = _SeekApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            bar = app.seek_bar
            bar.update_state(12.0, 94.0, playing=True)
            await pilot.pause(0.1)
            text = bar.render().plain
            assert text.startswith("⏸")
            assert "━" in text  # played portion
            assert "─" in text  # rest portion
            assert "0:12 / 1:34" in text

    async def test_paused_shows_play_icon(self) -> None:
        app = _SeekApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            bar = app.seek_bar
            bar.update_state(12.0, 94.0, playing=False)
            await pilot.pause(0.1)
            assert bar.render().plain.startswith("▶")

    async def test_unknown_duration_time_only(self) -> None:
        app = _SeekApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            bar = app.seek_bar
            bar.update_state(12.0, 0.0, playing=True)
            await pilot.pause(0.1)
            text = bar.render().plain
            assert "━" not in text
            assert "─" not in text

    async def test_narrow_width_20_columns(self) -> None:
        app = _SeekApp(width=20)
        async with app.run_test(size=(40, 10)) as pilot:
            bar = app.seek_bar
            bar.update_state(30.0, 94.0, playing=True)
            await pilot.pause(0.1)
            text = bar.render().plain
            assert len(text) <= 20

    async def test_half_cell_boundary_glyph(self) -> None:
        app = _SeekApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            bar = app.seek_bar
            bar.update_state(0.0, 94.0, playing=True)
            await pilot.pause(0.1)
            _bar_start, bar_w, _ = bar._compute_layout(60)
            # Choose a position that lands on an odd half-slot (mid-cell).
            half_slots = bar_w * 2
            odd_slot = 3  # 1.5 cells played
            fraction = odd_slot / half_slots
            position = fraction * 94.0
            bar.update_state(position, 94.0, playing=True)
            await pilot.pause(0.1)
            text = bar.render().plain
            assert "╸" in text, f"no half glyph in: {text!r} (bar_w={bar_w})"

    async def test_time_text_width_stable_no_jitter(self) -> None:
        """The bar start column must not move as position text changes."""
        app = _SeekApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            bar = app.seek_bar
            bar.update_state(0.0, 94.0, playing=True)
            await pilot.pause(0.05)
            bar_start_initial = bar._bar_start
            bar.update_state(59.0, 94.0, playing=True)
            await pilot.pause(0.05)
            assert bar._bar_start == bar_start_initial
            bar.update_state(94.0, 94.0, playing=True)
            await pilot.pause(0.05)
            assert bar._bar_start == bar_start_initial

    async def test_hour_long_duration_uses_hms(self) -> None:
        app = _SeekApp(width=80)
        async with app.run_test(size=(100, 10)) as pilot:
            bar = app.seek_bar
            bar.update_state(3661.0, 7200.0, playing=True)
            await pilot.pause(0.1)
            text = bar.render().plain
            assert "1:01:01 / 2:00:00" in text


class TestNoLayoutWhilePlaying:
    """update_state must repaint the row without requesting layout."""

    async def test_no_layout_requested(self) -> None:
        app = _SeekApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            bar = app.seek_bar
            bar.update_state(0.0, 94.0, playing=True)
            await pilot.pause(0.1)

            layout_calls = 0
            original = Screen._refresh_layout

            def counting_refresh_layout(self_screen) -> None:
                nonlocal layout_calls
                layout_calls += 1
                return original(self_screen)

            import unittest.mock as mock

            with mock.patch.object(Screen, "_refresh_layout", counting_refresh_layout):
                for i in range(20):
                    bar.update_state(float(i), 94.0, playing=True)
                    await pilot.pause(0.02)
            assert layout_calls == 0, f"layout requested {layout_calls} times"

    async def test_redraw_only_on_text_change(self) -> None:
        app = _SeekApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            bar = app.seek_bar
            bar.update_state(0.0, 94.0, playing=True)
            await pilot.pause(0.1)

            refresh_count = 0
            original_refresh = SeekBar.refresh

            def counting_refresh(self_bar, *args, **kwargs):
                nonlocal refresh_count
                refresh_count += 1
                return original_refresh(self_bar, *args, **kwargs)

            import unittest.mock as mock

            with mock.patch.object(SeekBar, "refresh", counting_refresh):
                # Same rendered text (position within same half-cell): no redraw.
                bar.update_state(0.0, 94.0, playing=True)
                await pilot.pause(0.05)
                first_count = refresh_count
                # Identify a position that renders identically: same second.
                bar.update_state(0.01, 94.0, playing=True)
                await pilot.pause(0.05)
                # 0.00 and 0.01 both render "0:00" and the same bar cells.
                assert refresh_count == first_count


class TestMouseInteraction:
    """Press, drag, release, leave, cancel through real mouse events."""

    async def test_click_icon_posts_pause_toggled(self) -> None:
        app = _SeekApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            bar = app.seek_bar
            bar.update_state(12.0, 94.0, playing=True)
            await pilot.pause(0.1)
            await pilot.click(SeekBar, offset=(0, 0))
            await pilot.pause(0.05)
            assert app.pause_toggles == 1
            assert len(app.requests) == 0

    async def test_press_on_bar_seeks(self) -> None:
        app = _SeekApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            bar = app.seek_bar
            bar.update_state(0.0, 94.0, playing=True)
            await pilot.pause(0.1)
            bar_start, bar_w, _ = bar._compute_layout(60)
            # Click in the middle of the bar.
            mid_x = bar_start + bar_w // 2
            await pilot.click(SeekBar, offset=(mid_x, 0))
            await pilot.pause(0.05)
            assert len(app.requests) >= 1
            # Middle of the bar ≈ half the duration.
            assert abs(app.requests[-1].position - 47.0) < 10.0

    async def test_drag_scrubs_and_release_sends_final(self) -> None:
        app = _SeekApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            bar = app.seek_bar
            bar.update_state(0.0, 94.0, playing=True)
            await pilot.pause(0.1)
            bar_start, bar_w, _ = bar._compute_layout(60)

            # Press at 25% of the bar.
            x1 = bar_start + bar_w // 4
            await pilot.mouse_down(SeekBar, offset=(x1, 0))
            await pilot.pause(0.05)
            assert bar.dragging

            # Drag to 75% of the bar (pointer may leave the row vertically).
            x2 = bar_start + (3 * bar_w) // 4
            await pilot.hover(SeekBar, offset=(x2, 0))
            await pilot.pause(0.15)  # let throttle window pass
            await pilot.hover(SeekBar, offset=(x2, 5))  # pointer below the row
            await pilot.pause(0.05)

            # Release.
            await pilot.mouse_up(SeekBar, offset=(x2, 0))
            await pilot.pause(0.05)
            assert not bar.dragging

            # Final seek must be sent.
            finals = [r for r in app.requests if r.final]
            assert len(finals) == 1
            assert abs(finals[0].position - 94.0 * 0.75) < 10.0

    async def test_drag_clamped_to_ends(self) -> None:
        app = _SeekApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            bar = app.seek_bar
            bar.update_state(0.0, 94.0, playing=True)
            await pilot.pause(0.1)
            bar_start, bar_w, _ = bar._compute_layout(60)

            await pilot.mouse_down(SeekBar, offset=(bar_start + 1, 0))
            await pilot.pause(0.05)
            # Drag to the leftmost valid column (clamps to bar start = position 0).
            await pilot.hover(SeekBar, offset=(0, 0))
            await pilot.pause(0.15)
            await pilot.mouse_up(SeekBar, offset=(0, 0))
            await pilot.pause(0.05)
            finals = [r for r in app.requests if r.final]
            assert finals
            assert finals[-1].position <= 5.0  # clamped near start

            # Now drag to the right edge of the screen (clamps to bar end).
            app.requests.clear()
            await pilot.mouse_down(SeekBar, offset=(bar_start + 1, 0))
            await pilot.pause(0.05)
            await pilot.hover(SeekBar, offset=(79, 0))  # far right of 80-col screen
            await pilot.pause(0.15)
            await pilot.mouse_up(SeekBar, offset=(79, 0))
            await pilot.pause(0.05)
            finals = [r for r in app.requests if r.final]
            assert finals
            assert finals[-1].position >= 89.0  # clamped near end

    async def test_update_state_ignored_while_dragging(self) -> None:
        app = _SeekApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            bar = app.seek_bar
            bar.update_state(0.0, 94.0, playing=True)
            await pilot.pause(0.1)
            bar_start, bar_w, _ = bar._compute_layout(60)

            x = bar_start + bar_w // 2
            await pilot.mouse_down(SeekBar, offset=(x, 0))
            await pilot.pause(0.05)
            drag_pos = bar._drag_position
            # Player reports a different position mid-drag: handle must not move.
            bar.update_state(10.0, 94.0, playing=True)
            await pilot.pause(0.05)
            assert bar._drag_position == drag_pos
            assert bar._position == 0.0  # stored position untouched
            await pilot.mouse_up(SeekBar, offset=(x, 0))
            await pilot.pause(0.05)

    async def test_after_final_seek_holds_target(self) -> None:
        app = _SeekApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            bar = app.seek_bar
            bar.update_state(0.0, 94.0, playing=True)
            await pilot.pause(0.1)
            bar_start, bar_w, _ = bar._compute_layout(60)

            x = bar_start + bar_w // 2
            await pilot.mouse_down(SeekBar, offset=(x, 0))
            await pilot.pause(0.05)
            await pilot.mouse_up(SeekBar, offset=(x, 0))
            await pilot.pause(0.05)

            target = bar._pending_seek
            assert target is not None
            # Player still reports the old position: bar holds the target.
            bar.update_state(1.0, 94.0, playing=True)
            await pilot.pause(0.05)
            assert bar._pending_seek == target
            assert bar._displayed_position() == target
            # Player catches up near the target: pending clears.
            bar.update_state(target, 94.0, playing=True)
            await pilot.pause(0.05)
            assert bar._pending_seek is None

    async def test_pending_seek_expires_after_timeout(self) -> None:
        app = _SeekApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            bar = app.seek_bar
            bar.update_state(0.0, 94.0, playing=True)
            await pilot.pause(0.1)
            bar_start, bar_w, _ = bar._compute_layout(60)
            x = bar_start + bar_w // 2
            await pilot.mouse_down(SeekBar, offset=(x, 0))
            await pilot.pause(0.05)
            await pilot.mouse_up(SeekBar, offset=(x, 0))
            await pilot.pause(0.05)
            assert bar._pending_seek is not None
            # Backdate the pending seek beyond the settle window.
            bar._pending_seek_time = time.monotonic() - 2.0
            bar.update_state(1.0, 94.0, playing=True)
            await pilot.pause(0.05)
            assert bar._pending_seek is None
            assert bar._position == 1.0

    async def test_capture_lost_cancels_drag(self) -> None:
        app = _SeekApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            bar = app.seek_bar
            bar.update_state(0.0, 94.0, playing=True)
            await pilot.pause(0.1)
            bar_start, bar_w, _ = bar._compute_layout(60)
            x = bar_start + bar_w // 2
            await pilot.mouse_down(SeekBar, offset=(x, 0))
            await pilot.pause(0.05)
            assert bar.dragging
            # Simulate capture loss (another widget grabs the mouse).
            app.capture_mouse(None)
            await pilot.pause(0.1)
            assert not bar.dragging

    async def test_cancel_drag_public_method(self) -> None:
        app = _SeekApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            bar = app.seek_bar
            bar.update_state(0.0, 94.0, playing=True)
            await pilot.pause(0.1)
            bar_start, bar_w, _ = bar._compute_layout(60)
            x = bar_start + bar_w // 2
            await pilot.mouse_down(SeekBar, offset=(x, 0))
            await pilot.pause(0.05)
            assert bar.dragging
            bar.cancel_drag()
            await pilot.pause(0.05)
            assert not bar.dragging

    async def test_hover_shows_handle(self) -> None:
        app = _SeekApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            bar = app.seek_bar
            bar.update_state(0.0, 94.0, playing=True)
            await pilot.pause(0.1)
            bar_start, bar_w, _ = bar._compute_layout(60)
            x = bar_start + bar_w // 3
            await pilot.hover(SeekBar, offset=(x, 0))
            await pilot.pause(0.05)
            assert bar._hover_column is not None
            text = bar.render().plain
            assert "╺" in text
            # Hover away clears the handle.
            await pilot.hover(SeekBar, offset=(0, 5))
            await pilot.pause(0.05)


class TestThrottling:
    """Drag seeks are throttled to ~10/second plus one final seek."""

    async def test_drag_seek_throttled(self) -> None:
        app = _SeekApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            bar = app.seek_bar
            bar.update_state(0.0, 94.0, playing=True)
            await pilot.pause(0.1)
            bar_start, bar_w, _ = bar._compute_layout(60)

            # Start a drag via real mouse down.
            await pilot.mouse_down(SeekBar, offset=(bar_start + 1, 0))
            await pilot.pause(0.02)
            initial_count = len(app.requests)
            assert initial_count >= 1  # the initial press sends one seek

            # Inject 30 mouse-move events directly, 10ms apart in monotonic
            # time, by calling the handler with synthetic events.  This
            # tests the throttle logic without pilot.hover's ~64ms overhead.
            from textual import events as tx_events
            from textual.geometry import Offset

            base_time = time.monotonic()
            for i in range(30):
                x = float(bar_start + 1 + (i % bar_w))
                event = tx_events.MouseMove(
                    widget=bar,
                    x=x,
                    y=0.0,
                    delta_x=1,
                    delta_y=0,
                    button=1,
                    shift=False,
                    meta=False,
                    ctrl=False,
                    screen_x=x,
                    screen_y=0.0,
                )
                # Simulate events arriving 10ms apart by adjusting the
                # throttle clock: we monkeypatch time.monotonic briefly.
                bar.on_mouse_move(event)
                # Busy-wait 10ms to simulate real event spacing.
                target = base_time + (i + 1) * 0.01
                while time.monotonic() < target:
                    pass

            during_drag = len(app.requests) - initial_count
            # 30 moves at 10ms each = 300ms; at 100ms throttle, at most
            # ~3-4 seeks during the drag (plus the initial press seek).
            assert during_drag <= 5, f"too many seeks during drag: {during_drag}"

            # Release sends exactly one final seek.
            await pilot.mouse_up(SeekBar, offset=(bar_start + 20, 0))
            await pilot.pause(0.05)
            finals = [r for r in app.requests if r.final]
            assert len(finals) == 1


# ----------------------------------------------------------------------
# Click bubbling: icon/bar clicks (and the Click generated after a drag)
# must not reach the parent row; time-text clicks and wheel events must.
# ----------------------------------------------------------------------


class _ClickRecorder(Vertical):
    """Parent widget that records Click/wheel events bubbling from the bar."""

    def __init__(self, bar: SeekBar) -> None:
        super().__init__()
        self.bar = bar
        self.clicks: list[tuple[int, int]] = []
        self.wheel_events = 0

    def compose(self) -> ComposeResult:
        yield self.bar

    def on_click(self, event) -> None:
        self.clicks.append((event.x, event.y))

    def on_mouse_scroll_down(self, event) -> None:
        self.wheel_events += 1


class _ClickApp(App[None]):
    CSS = "_ClickRecorder { height: auto; }"

    def __init__(self, width: int = 60) -> None:
        super().__init__()
        self._width = width
        self.bar = SeekBar()
        self.recorder = _ClickRecorder(self.bar)
        self.requests: list[SeekRequested] = []
        self.pause_toggles = 0

    def compose(self) -> ComposeResult:
        yield self.recorder

    def on_mount(self) -> None:
        self.bar.styles.width = self._width

    def on_seek_bar_seek_requested(self, message: SeekRequested) -> None:
        self.requests.append(message)

    def on_seek_bar_pause_toggled(self, message: PauseToggled) -> None:
        self.pause_toggles += 1


def _time_text_x(bar: SeekBar, width: int) -> int:
    """First column of the time text for the bar's current layout."""
    bar_start, bar_w, _time_w = bar._compute_layout(width)
    if bar_w > 0:
        return bar_start + bar_w + 2  # skip the gap after the bar
    return 1 + 2  # no bar: time text follows the icon gap


def _post_click(app: _ClickApp, x: int, y: int = 0) -> None:
    """Deliver a Click at screen coordinates the way the App would.

    Posting through the app marks the event forwarded, so it is delivered
    once to the widget under the point and bubbles from there.
    """
    from textual import events as tx_events

    app.post_message(
        tx_events.Click(
            widget=None,
            x=x,
            y=y,
            delta_x=0,
            delta_y=0,
            button=1,
            shift=False,
            meta=False,
            ctrl=False,
            screen_x=x,
            screen_y=y,
        )
    )


class TestClickBubbling:
    """The generated Click must not select the message row underneath."""

    async def test_click_icon_does_not_bubble(self) -> None:
        app = _ClickApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            app.bar.update_state(12.0, 94.0, playing=True)
            await pilot.pause(0.1)
            await pilot.click(SeekBar, offset=(0, 0))
            await pilot.pause(0.05)
            assert app.pause_toggles == 1
            assert app.recorder.clicks == []

    async def test_click_bar_does_not_bubble(self) -> None:
        app = _ClickApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            app.bar.update_state(0.0, 94.0, playing=True)
            await pilot.pause(0.1)
            bar_start, bar_w, _ = app.bar._compute_layout(60)
            await pilot.click(SeekBar, offset=(bar_start + bar_w // 2, 0))
            await pilot.pause(0.05)
            assert app.requests  # the press still seeks
            assert app.recorder.clicks == []

    async def test_click_time_text_bubbles(self) -> None:
        app = _ClickApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            app.bar.update_state(12.0, 94.0, playing=True)
            await pilot.pause(0.1)
            time_x = _time_text_x(app.bar, 60)
            await pilot.click(SeekBar, offset=(time_x, 0))
            await pilot.pause(0.05)
            assert len(app.recorder.clicks) == 1
            assert app.pause_toggles == 0
            assert app.requests == []

    async def test_click_after_drag_does_not_bubble(self) -> None:
        """The Click generated for a drag release is stopped, even when the
        release lands on the time text (outside the bar columns)."""
        app = _ClickApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            app.bar.update_state(0.0, 94.0, playing=True)
            await pilot.pause(0.1)
            bar_start, bar_w, _ = app.bar._compute_layout(60)
            time_x = _time_text_x(app.bar, 60)

            await pilot.mouse_down(SeekBar, offset=(bar_start + 1, 0))
            await pilot.pause(0.05)
            assert app.bar.dragging
            await pilot.hover(SeekBar, offset=(time_x, 0))
            await pilot.pause(0.15)
            await pilot.mouse_up(SeekBar, offset=(time_x, 0))
            await pilot.pause(0.05)
            assert not app.bar.dragging
            assert app.requests  # the drag still seeks

            # Textual generates a Click for the release; it must be stopped
            # even though the release x hit-tests as time text.
            _post_click(app, time_x)
            await pilot.pause(0.05)
            assert app.recorder.clicks == []

    async def test_time_text_click_after_drag_still_bubbles(self) -> None:
        """Once a new press starts, suppression ends: a later standalone
        time-text click bubbles to the parent again."""
        app = _ClickApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            app.bar.update_state(0.0, 94.0, playing=True)
            await pilot.pause(0.1)
            bar_start, bar_w, _ = app.bar._compute_layout(60)
            time_x = _time_text_x(app.bar, 60)

            await pilot.mouse_down(SeekBar, offset=(bar_start + 1, 0))
            await pilot.pause(0.05)
            await pilot.mouse_up(SeekBar, offset=(bar_start + 1, 0))
            await pilot.pause(0.05)
            _post_click(app, bar_start + 1)
            await pilot.pause(0.05)
            assert app.recorder.clicks == []

            # A fresh press on the time text clears suppression.
            await pilot.click(SeekBar, offset=(time_x, 0))
            await pilot.pause(0.05)
            assert len(app.recorder.clicks) == 1

    async def test_wheel_events_keep_bubbling(self) -> None:
        from textual import events as tx_events

        app = _ClickApp(width=60)
        async with app.run_test(size=(80, 10)) as pilot:
            app.bar.update_state(12.0, 94.0, playing=True)
            await pilot.pause(0.1)
            # Wheel over the bar (screen row 0), delivered through the app.
            app.post_message(
                tx_events.MouseScrollDown(
                    widget=None,
                    x=10,
                    y=0,
                    delta_x=0,
                    delta_y=0,
                    button=1,
                    shift=False,
                    meta=False,
                    ctrl=False,
                    screen_x=10,
                    screen_y=0,
                )
            )
            await pilot.pause(0.05)
            assert app.recorder.wheel_events == 1
