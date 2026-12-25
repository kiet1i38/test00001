"""Unit tests for identity-based, group-safe message windows."""

from __future__ import annotations

import random

from m_tui.message_window import (
    initial_window,
    grow_window,
    reconcile_window,
    trim_window,
    units_for_window,
)


def singles(count: int) -> list[list[int]]:
    return [[index] for index in range(count)]


def test_initial_window_is_newest_and_fills_two_viewports() -> None:
    keys = list(range(500))
    assert initial_window(keys, singles(500), viewport_rows=55).start == 420
    assert initial_window(keys, singles(500), viewport_rows=100).start == 400
    assert initial_window(keys, singles(500), viewport_rows=200).start == 300
    assert initial_window(keys[:20], singles(20), viewport_rows=200).start == 0
    assert initial_window([], []).keys == ()


def test_group_safe_initial_and_grow_boundaries() -> None:
    keys = list("abcdef")
    units = [[0, 1, 2], [3], [4, 5]]
    window = initial_window(keys, units, minimum=4)
    assert (window.start, window.end) == (0, 6)
    assert units_for_window(units, window) == units

    previous = initial_window(keys, singles(6), minimum=3)
    grown = grow_window(keys, units, previous, amount=1)
    assert grown.start == 0
    assert grown.keys == tuple(keys)
    assert units_for_window(units, grown) == units


def test_reconcile_uses_identity_after_prepend_and_append() -> None:
    keys = list(range(200))
    previous = initial_window(keys, singles(200))
    changed = list(range(-20, 0)) + keys + [200, 201]
    reconciled = reconcile_window(changed, singles(len(changed)), previous)
    assert reconciled.keys[0] == previous.keys[0]
    assert reconciled.start == changed.index(previous.keys[0])
    assert reconciled.keys[-2:] == (200, 201)

    grown = grow_window(changed, singles(len(changed)), previous, amount=40)
    assert grown.start == changed.index(previous.keys[0]) - 40
    assert set(previous.keys) <= set(grown.keys)


def test_reconcile_skips_deleted_identities() -> None:
    keys = list(range(100))
    previous = initial_window(keys, singles(100))
    removed = previous.keys[:3]
    changed = [key for key in keys if key not in removed]
    reconciled = reconcile_window(changed, singles(len(changed)), previous)
    assert reconciled.keys[0] == previous.keys[3]


def test_grow_can_ensure_a_trimmed_identity() -> None:
    keys = list(range(500))
    previous = initial_window(keys, singles(500))
    trimmed = trim_window(keys, singles(500), previous, target=80, threshold=10)
    ensured = grow_window(
        keys,
        singles(500),
        trimmed,
        amount=0,
        ensure=keys[100],
    )
    assert ensured.start == 100
    assert keys[100] in ensured.keys


def test_trim_only_above_threshold_and_preserves_newest() -> None:
    keys = list(range(500))
    previous = initial_window(keys, singles(500))
    grown = grow_window(keys, singles(500), previous, amount=500)
    unchanged = trim_window(keys, singles(500), grown, threshold=500)
    assert unchanged == grown
    trimmed = trim_window(keys, singles(500), grown, target=80, threshold=200)
    assert trimmed.start == 420
    assert trimmed.keys[-1] == keys[-1]


def test_seeded_random_prepend_append_remove_and_grow() -> None:
    rng = random.Random(73421)
    keys = list(range(300))
    next_key = 1_000
    previous = initial_window(keys, singles(len(keys)))

    for _ in range(250):
        operation = rng.randrange(10)
        if operation <= 2:
            added = list(range(next_key, next_key + rng.randint(1, 8)))
            next_key += len(added)
            keys = added + keys
        elif operation <= 5:
            added = list(range(next_key, next_key + rng.randint(1, 5)))
            next_key += len(added)
            keys.extend(added)
        elif operation <= 7 and keys:
            victims = {rng.choice(keys) for _ in range(rng.randint(1, 4))}
            keys = [key for key in keys if key not in victims]

        old_keys = set(previous.keys)
        if operation == 9:
            previous = grow_window(
                keys,
                singles(len(keys)),
                previous,
                amount=40,
            )
        elif operation == 8 and len(keys) > 250:
            previous = trim_window(
                keys,
                singles(len(keys)),
                previous,
                target=80,
                threshold=200,
            )
        else:
            previous = reconcile_window(keys, singles(len(keys)), previous)

        assert previous.keys == tuple(keys[previous.start:previous.end])
        assert previous.end == len(keys)
        assert not (old_keys & set(keys)) - set(previous.keys) or operation in {8, 9}
        if previous.keys:
            assert units_for_window(singles(len(keys)), previous) == [
                [index] for index in range(previous.start, previous.end)
            ]


def test_random_group_boundaries_are_never_split() -> None:
    rng = random.Random(991)
    keys = list(range(120))
    units: list[list[int]] = []
    index = 0
    while index < len(keys):
        size = rng.randint(1, 5)
        units.append(list(range(index, min(len(keys), index + size))))
        index += size
    previous = initial_window(keys, units, minimum=17)
    for amount in (0, 1, 7, 40, 200):
        previous = grow_window(keys, units, previous, amount=amount)
        mounted_units = units_for_window(units, previous)
        flattened = [entry for unit in mounted_units for entry in unit]
        assert flattened == list(range(previous.start, previous.end))
        for unit in units:
            overlap = set(unit) & set(range(previous.start, previous.end))
            assert not overlap or set(unit) <= set(range(previous.start, previous.end))


def test_reconcile_fills_window_after_few_cached_messages() -> None:
    keys = list(range(500))
    few = initial_window(keys[-3:], singles(3))
    assert (few.start, few.end) == (0, 3)
    filled = reconcile_window(keys, singles(500), few)
    assert (filled.start, filled.end) == (420, 500)
