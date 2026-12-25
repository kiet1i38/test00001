"""A one-row seek bar widget for audio and video playback.

The bar shows ``▶  ━━━━━╸────  0:12 / 1:34`` with half-cell precision.
It owns no player: it posts ``SeekRequested`` and ``PauseToggled`` messages
and exposes ``update_state(position, duration, playing)`` for the owner to
push player state into.  While the user drags, incoming state must not move
the handle; after a final seek the bar holds the target until the player
reports a position near it (or about a second passes).
"""

from __future__ import annotations

import math
import time

from rich.style import Style
from rich.text import Text
from textual import events
from textual.message import Message
from textual.widget import Widget

COLOR_PLAYED = "#5eead4"
COLOR_REST = "#28545a"
COLOR_TEXT = "#86aeb2"

# Glyphs for half-cell precision.
GLYPH_FULL = "━"  # U+2501 heavy horizontal — fully played cell
GLYPH_HALF = "╸"  # U+2578 heavy left — left half played
GLYPH_EMPTY = "─"  # U+2500 light horizontal — unplayed cell
GLYPH_HANDLE = "╺"  # U+257A heavy right — hover/drag handle

ICON_PLAY = "▶"
ICON_PAUSE = "⏸"

MIN_BAR_COLUMNS = 12
FULL_WIDTH_DURATION = 600.0  # 10 minutes: at or above this, use full width
DRAG_THROTTLE_SECONDS = 0.1  # at most ~10 seeks per second while dragging
SEEK_SETTLE_SECONDS = 1.0  # hold a final seek target this long
SEEK_TOLERANCE = 0.5  # player position within this of target clears pending

# Layout: icon(1) + gap(2) + bar(N) + gap(2) + time(M)
ICON_WIDTH = 1
GAP_WIDTH = 2


def bar_columns(duration: float, available: int) -> int:
    """Return the bar width in columns for ``duration`` and ``available``.

    Media of 10 minutes or more uses the full available width.  Shorter
    media gets a shorter bar on a square-root scale, with a minimum of 12
    columns (or what fits) and never more than ``available``.  Unknown
    duration (<= 0) returns 0: the caller draws time text only.
    """
    available = max(0, int(available))
    if available == 0 or duration <= 0:
        return 0
    if duration >= FULL_WIDTH_DURATION:
        return available
    cols = round(available * math.sqrt(min(duration, FULL_WIDTH_DURATION) / FULL_WIDTH_DURATION))
    if available < MIN_BAR_COLUMNS:
        return available
    return max(MIN_BAR_COLUMNS, min(cols, available))


def format_time(seconds: float) -> str:
    """Format seconds as m:ss, or h:mm:ss from one hour up."""
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _time_pair_width(duration: float) -> int:
    """Width of the 'pos / dur' text, reserved so the bar never jitters."""
    dur_str = format_time(duration)
    return len(dur_str) + 3 + len(dur_str)


def _format_time_pair(position: float, duration: float) -> str:
    """Format 'pos / dur' with both sides at the duration's width."""
    dur_str = format_time(duration)
    width = len(dur_str)
    pos_str = format_time(position)
    if len(pos_str) < width:
        pos_str = pos_str.rjust(width)
    elif len(pos_str) > width:
        pos_str = pos_str[-width:]
    return f"{pos_str} / {dur_str}"


class SeekRequested(Message, namespace="seek_bar"):
    """Posted when the user requests a seek.  ``final`` is True on release."""

    def __init__(self, position: float, final: bool) -> None:
        self.position = position
        self.final = final
        super().__init__()

    def __repr__(self) -> str:
        return f"SeekRequested(position={self.position:.2f}, final={self.final})"


class PauseToggled(Message, namespace="seek_bar"):
    """Posted when the user clicks the play/pause icon."""

    def __repr__(self) -> str:
        return "PauseToggled()"


class SeekBar(Widget):
    """One-row seek bar: icon, half-cell progress bar, time text.

    Layout: ``▶  ━━━━━╸────  0:12 / 1:34``.  The bar width follows
    :func:`bar_columns`; the time suffix reserves the width of the total
    duration so the bar never jitters as the position text changes.
    """

    can_focus = False

    DEFAULT_CSS = """
    SeekBar {
        height: 1;
        width: 100%;
    }
    """

    def __init__(self, label: str = "") -> None:
        super().__init__()
        self._position = 0.0
        self._duration = 0.0
        self._playing = False
        self._label = label
        self._dragging = False
        self._drag_position = 0.0
        self._hover_column: int | None = None
        self._pending_seek: float | None = None
        self._pending_seek_time = 0.0
        self._last_drag_seek_sent = 0.0
        self._last_rendered = ""
        self._bar_start = 0  # column where the bar begins
        self._bar_width = 0
        # Set when a drag ends: the Click Textual generates for the release
        # must be stopped even when it lands outside the bar columns.
        self._suppress_click = False

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def update_state(self, position: float, duration: float, playing: bool) -> None:
        """Push player state into the bar.

        While dragging, ``position`` is ignored (the drag preview wins).
        After a final seek, the bar keeps showing the target until the
        player reports a position near it or ~1 s passes.
        """
        self._duration = max(0.0, duration)
        self._playing = playing
        if self._dragging:
            self._refresh_if_changed()
            return
        if self._pending_seek is not None:
            if abs(position - self._pending_seek) <= SEEK_TOLERANCE:
                self._pending_seek = None
            elif time.monotonic() - self._pending_seek_time > SEEK_SETTLE_SECONDS:
                self._pending_seek = None
            else:
                # Still waiting for the player to catch up; hold the target.
                self._refresh_if_changed()
                return
        self._position = max(0.0, position)
        self._refresh_if_changed()

    @property
    def dragging(self) -> bool:
        return self._dragging

    def set_label(self, label: str) -> None:
        """Set an optional trailing label, shown only when columns remain."""
        if label == self._label:
            return
        self._label = label
        self._refresh_if_changed()

    def cancel_drag(self) -> None:
        """Cancel an in-progress drag (e.g. on Escape from the owner)."""
        self._cancel_drag()

    # ------------------------------------------------------------------
    # Layout helpers
    # ------------------------------------------------------------------

    def _compute_layout(self, width: int) -> tuple[int, int, int]:
        """Return (bar_start, bar_width, time_width) for the given width.

        Layout: icon(1) + gap(2) + bar(N) + gap(2) + time(M).
        """
        time_w = _time_pair_width(self._duration) if self._duration > 0 else 0
        prefix_w = ICON_WIDTH + GAP_WIDTH  # icon + gap before bar
        suffix_w = (GAP_WIDTH + time_w) if time_w > 0 else 0
        available_for_bar = width - prefix_w - suffix_w
        if self._duration > 0 and available_for_bar > 0:
            bar_w = bar_columns(self._duration, available_for_bar)
        else:
            bar_w = 0
        bar_start = prefix_w
        return bar_start, bar_w, time_w

    def _column_for_position(self, position: float, bar_w: int, duration: float) -> int:
        """Map a position in seconds to a bar column index (0-based)."""
        if duration <= 0 or bar_w <= 0:
            return 0
        fraction = min(1.0, max(0.0, position / duration))
        col = int(fraction * bar_w)
        return min(col, bar_w - 1)

    def _position_for_x(self, x: int) -> float:
        """Map a widget column x to a position in seconds."""
        if self._duration <= 0 or self._bar_width <= 0:
            return 0.0
        bar_col = x - self._bar_start
        bar_col = min(max(0, bar_col), self._bar_width - 1)
        fraction = (bar_col + 0.5) / self._bar_width
        return fraction * self._duration

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------

    def _displayed_position(self) -> float:
        if self._dragging:
            return self._drag_position
        if self._pending_seek is not None:
            return self._pending_seek
        return self._position

    def _build_text(self, width: int) -> Text:
        """Build the full row as a Rich Text for the given widget width."""
        bar_start, bar_w, time_w = self._compute_layout(width)
        self._bar_start = bar_start
        self._bar_width = bar_w

        position = self._displayed_position()
        duration = self._duration

        text = Text()
        # Icon.
        icon = ICON_PAUSE if self._playing else ICON_PLAY
        text.append(icon, style=Style(color=COLOR_TEXT, bold=True))
        # Gap before bar.
        text.append(" " * GAP_WIDTH)

        if bar_w > 0 and duration > 0:
            fraction = min(1.0, max(0.0, position / duration))
            half_slots = bar_w * 2
            played_slots = int(round(fraction * half_slots))
            played_slots = min(max(0, played_slots), half_slots)

            # Determine handle column (hover or drag).
            handle_col: int | None = None
            if self._dragging:
                handle_col = self._column_for_position(self._drag_position, bar_w, duration)
            elif self._hover_column is not None:
                handle_col = self._hover_column

            played_style = Style(color=COLOR_PLAYED)
            rest_style = Style(color=COLOR_REST)
            handle_style = Style(color=COLOR_TEXT, reverse=True)

            for col in range(bar_w):
                if handle_col is not None and col == handle_col:
                    text.append(GLYPH_HANDLE, style=handle_style)
                    continue
                slot_lo = col * 2
                slot_hi = col * 2 + 2
                if played_slots >= slot_hi:
                    text.append(GLYPH_FULL, style=played_style)
                elif played_slots <= slot_lo:
                    text.append(GLYPH_EMPTY, style=rest_style)
                else:
                    text.append(GLYPH_HALF, style=played_style)

            # Gap after bar.
            text.append(" " * GAP_WIDTH)

        if duration > 0:
            pair = _format_time_pair(position, duration)
            text.append(pair, style=Style(color=COLOR_TEXT))
        if self._label:
            # The duration-scaled bar leaves room for a label on shorter
            # media.  At ten minutes and above it uses the full width, so
            # the label is omitted rather than stealing columns from it.
            text.append(f"  {self._label}", style=Style(color=COLOR_TEXT))

        # Pad or trim to exactly ``width`` columns.
        plain_len = len(text.plain)
        if plain_len < width:
            text.append(" " * (width - plain_len))
        elif plain_len > width:
            text.truncate(width)
        return text

    def render(self) -> Text:
        width = self.size.width
        if width <= 0:
            width = 80
        return self._build_text(width)

    def _refresh_if_changed(self) -> None:
        """Repaint only this row, and only when the drawn text changes."""
        width = self.size.width
        if width <= 0:
            width = 80
        new_text = self._build_text(width)
        new_plain = new_text.plain
        if new_plain != self._last_rendered:
            self._last_rendered = new_plain
            self.refresh()

    # ------------------------------------------------------------------
    # Mouse handling
    # ------------------------------------------------------------------

    def _hit_test(self, x: int) -> str:
        """Return 'icon', 'bar', 'time', or 'none' for widget column x."""
        if x < ICON_WIDTH:
            return "icon"
        bar_start, bar_w, _time_w = self._compute_layout(self.size.width or 80)
        if bar_w > 0:
            if bar_start <= x < bar_start + bar_w:
                return "bar"
            if x >= bar_start + bar_w:
                return "time"
            return "none"
        # No bar: everything after the icon is time text.
        return "time"

    def on_mouse_down(self, event: events.MouseDown) -> None:
        # A new press starts a new gesture: any drag-suppression from a
        # previous gesture no longer applies.
        self._suppress_click = False
        hit = self._hit_test(int(event.x))
        if hit == "icon":
            event.stop()
            self.post_message(PauseToggled())
            return
        if hit == "bar" and self._duration > 0:
            event.stop()
            self._dragging = True
            self._drag_position = self._position_for_x(int(event.x))
            self._last_drag_seek_sent = 0.0
            self.capture_mouse()
            self._send_drag_seek(final=False, force=True)
            self._refresh_if_changed()

    def on_mouse_move(self, event: events.MouseMove) -> None:
        x = int(event.x)
        if self._dragging:
            event.stop()
            self._drag_position = self._position_for_x(x)
            self._send_drag_seek(final=False, force=False)
            self._refresh_if_changed()
            return
        # Hover handle.
        hit = self._hit_test(x)
        if hit == "bar" and self._duration > 0:
            bar_start, bar_w, _ = self._compute_layout(self.size.width or 80)
            new_hover = x - bar_start
            if 0 <= new_hover < bar_w and new_hover != self._hover_column:
                self._hover_column = new_hover
                self._refresh_if_changed()
        elif self._hover_column is not None:
            self._hover_column = None
            self._refresh_if_changed()

    def on_mouse_up(self, event: events.MouseUp) -> None:
        if not self._dragging:
            return
        event.stop()
        self._dragging = False
        self._suppress_click = True
        self._drag_position = self._position_for_x(int(event.x))
        self.release_mouse()
        self._send_drag_seek(final=True, force=True)
        # Hold the target until the player catches up.
        self._pending_seek = self._drag_position
        self._pending_seek_time = time.monotonic()
        self._hover_column = None
        self._refresh_if_changed()

    def on_click(self, event: events.Click) -> None:
        """Stop the Click the App generates after icon/bar presses and drags.

        The MouseDown/MouseUp above are already stopped, but Textual
        generates the Click event separately, and it would otherwise bubble
        up and select the message row underneath the bar.  Clicks on the
        time text keep bubbling (they select the row on purpose), and wheel
        events are never handled here at all.
        """
        suppress = self._suppress_click
        self._suppress_click = False
        hit = self._hit_test(int(event.x))
        if suppress or hit in ("icon", "bar"):
            event.stop()

    def on_mouse_release(self, event: events.MouseRelease) -> None:
        """Capture was lost (not via our own release_mouse): cancel drag."""
        if self._dragging:
            self._cancel_drag()

    def on_leave(self, event: events.Leave) -> None:
        if self._hover_column is not None and not self._dragging:
            self._hover_column = None
            self._refresh_if_changed()

    def _cancel_drag(self) -> None:
        if not self._dragging:
            return
        self._dragging = False
        self._hover_column = None
        try:
            self.release_mouse()
        except Exception:
            pass
        self._refresh_if_changed()

    def _send_drag_seek(self, *, final: bool, force: bool) -> None:
        """Send a seek for the current drag position, throttled."""
        now = time.monotonic()
        if not final and not force:
            if now - self._last_drag_seek_sent < DRAG_THROTTLE_SECONDS:
                return
        self._last_drag_seek_sent = now
        self.post_message(SeekRequested(self._drag_position, final))

    # Wheel events are intentionally not handled: they bubble up to the
    # chat for scrolling.  Clicks on the bar and icon are stopped above
    # (MouseDown/MouseUp and the generated Click) so they do not bubble
    # to message selection; clicks on the time text keep bubbling.


__all__ = [
    "COLOR_PLAYED",
    "COLOR_REST",
    "COLOR_TEXT",
    "PauseToggled",
    "SeekBar",
    "SeekRequested",
    "bar_columns",
    "format_time",
]
