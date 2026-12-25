"""Pure bookkeeping for the mounted suffix of a message list.

The app computes widget keys and media units over *all* messages.  This module
only chooses a contiguous, group-safe slice; it never imports UI code or owns
widgets.  Identities, rather than saved indices, survive prepends and removal.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil
from typing import Generic, Hashable, Sequence, TypeVar

Key = TypeVar("Key", bound=Hashable)


@dataclass(frozen=True)
class WindowSlice(Generic[Key]):
    """A half-open entry range and the identities mounted in that range."""

    start: int
    end: int
    keys: tuple[Key, ...]

    def __bool__(self) -> bool:
        return bool(self.keys)


def _group_safe_bounds(
    start: int,
    end: int,
    count: int,
    units: Sequence[Sequence[int]],
) -> tuple[int, int]:
    """Expand a range so no media unit is split at either boundary."""
    start = min(max(0, start), count)
    end = min(max(start, end), count)
    if start == end:
        return start, end
    owners = [-1] * count
    for unit_index, unit in enumerate(units):
        for entry_index in unit:
            if 0 <= entry_index < count:
                owners[entry_index] = unit_index
    if any(owner < 0 for owner in owners):
        raise ValueError("media units must cover every entry exactly once")
    first_unit = units[owners[start]]
    last_unit = units[owners[end - 1]]
    return min(first_unit), max(last_unit) + 1


def _make_slice(
    keys: Sequence[Key],
    units: Sequence[Sequence[int]],
    start: int,
    end: int,
) -> WindowSlice[Key]:
    start, end = _group_safe_bounds(start, end, len(keys), units)
    return WindowSlice(start, end, tuple(keys[start:end]))


def initial_window(
    keys: Sequence[Key],
    units: Sequence[Sequence[int]],
    *,
    minimum: int = 80,
    viewport_rows: int = 0,
    rows_per_message: float = 2.0,
) -> WindowSlice[Key]:
    """Return the newest window, large enough for about two viewports.

    Two rows per plain message is a conservative estimate: wrapped text and
    media only need fewer messages, while the group-safe expansion can add a
    few more.  The minimum keeps ordinary opening behavior predictable.
    """
    count = len(keys)
    if not count:
        return WindowSlice(0, 0, ())
    rows_per_message = max(0.1, rows_per_message)
    viewport_target = ceil(max(0, viewport_rows) * 2 / rows_per_message)
    target = min(count, max(0, minimum, viewport_target))
    return _make_slice(keys, units, count - target, count)


def reconcile_window(
    keys: Sequence[Key],
    units: Sequence[Sequence[int]],
    previous: WindowSlice[Key],
    *,
    minimum: int = 80,
    viewport_rows: int = 0,
) -> WindowSlice[Key]:
    """Keep the same mounted identities after arbitrary list edits.

    The first surviving previously mounted identity becomes the new start.
    Newly appended entries are included; newly prepended entries remain
    outside until an explicit grow.  If every old identity disappeared, a
    fresh initial window is the only identity-independent safe fallback.
    """
    if not keys:
        return WindowSlice(0, 0, ())
    positions = {key: index for index, key in enumerate(keys)}
    start = next(
        (positions[key] for key in previous.keys if key in positions),
        None,
    )
    if start is None:
        return initial_window(
            keys,
            units,
            minimum=minimum,
            viewport_rows=viewport_rows,
        )
    # A few cached messages can be followed by a full page: fill the window.
    if previous.start == 0:
        start = min(start, max(0, len(keys) - max(minimum, viewport_rows)))
    return _make_slice(keys, units, start, len(keys))


def grow_window(
    keys: Sequence[Key],
    units: Sequence[Sequence[int]],
    previous: WindowSlice[Key],
    *,
    amount: int = 40,
    ensure: Key | None = None,
    minimum: int = 80,
    viewport_rows: int = 0,
) -> WindowSlice[Key]:
    """Grow upward from memory, optionally through one required identity."""
    base = reconcile_window(
        keys,
        units,
        previous,
        minimum=minimum,
        viewport_rows=viewport_rows,
    )
    if not keys:
        return base
    start = max(0, base.start - max(0, amount))
    if ensure is not None:
        position = next(
            (index for index, key in enumerate(keys) if key == ensure),
            None,
        )
        if position is not None:
            start = min(start, position)
    return _make_slice(keys, units, start, base.end)


def trim_window(
    keys: Sequence[Key],
    units: Sequence[Sequence[int]],
    previous: WindowSlice[Key],
    *,
    target: int = 80,
    threshold: int = 200,
    minimum: int = 80,
    viewport_rows: int = 0,
) -> WindowSlice[Key]:
    """Trim an oversized suffix from the top, never across a media unit."""
    base = reconcile_window(
        keys,
        units,
        previous,
        minimum=minimum,
        viewport_rows=viewport_rows,
    )
    if base.end - base.start <= threshold:
        return base
    start = max(base.start, base.end - max(1, target))
    return _make_slice(keys, units, start, base.end)


def units_for_window(
    units: Sequence[Sequence[int]],
    window: WindowSlice[object],
) -> list[list[int]]:
    """Return whole global units contained by a group-safe window."""
    return [
        list(unit)
        for unit in units
        if unit and unit[0] >= window.start and unit[-1] < window.end
    ]
