"""Idle-time garbage-collection tuning for the messenger UI.

Full collections pause the UI for 150-220 ms with hundreds of messages
mounted.  This module raises the gen0 threshold and runs ``gc.collect()`` +
``gc.freeze()`` only when the app has been idle for a moment AND the heap is
"dirty" — something worth collecting changed since the last collect (a chat
opened or closed, 50+ widgets mounted/removed, playback or the photo viewer
closed).  One idle collect clears the dirty flag; a poll that changes
nothing never sets it, so a quiet app costs no collection CPU at all.

The heap is unfrozen on every chat switch (and before each collect) so
closed chats and evicted photos can actually be freed, and the interpreter
defaults are restored when the app exits.  Objects created after a freeze
stay in the normal generations and are collected by ordinary gen0/1/2
collections.
"""

from __future__ import annotations

import gc
import time

GEN0_THRESHOLD = 20000
"""Gen0 collection threshold while the app runs (interpreter default: 700)."""

IDLE_SECONDS = 0.5
"""Quiet time since the last input before a collection may run."""

WIDGET_CHURN_DIRTY = 50
"""Mounted/removed widgets since the last collect that mark the heap dirty."""

_installed = False
_saved_threshold: tuple[int, int, int] | None = None
_frozen = False
_dirty = False
_churn = 0
_last_input = 0.0


def install() -> None:
    """Raise the gen0 threshold; save the interpreter defaults for restore()."""
    global _installed, _saved_threshold, _last_input, _dirty, _churn
    if _installed:
        return
    _saved_threshold = gc.get_threshold()
    gc.set_threshold(GEN0_THRESHOLD, _saved_threshold[1], _saved_threshold[2])
    _installed = True
    _last_input = time.monotonic()
    _dirty = False
    _churn = 0


def note_input() -> None:
    """Record input activity; collections wait for IDLE_SECONDS of quiet."""
    global _last_input
    _last_input = time.monotonic()


def is_dirty() -> bool:
    """True when something worth collecting changed since the last collect."""
    return _dirty


def mark_dirty() -> bool:
    """Mark the heap dirty; returns True only on the clean->dirty transition.

    Callers use the transition to arm a one-shot idle timer, so repeated
    marks while already dirty cost nothing.
    """
    global _dirty
    if _dirty:
        return False
    _dirty = True
    return True


def note_widget_churn(n: int = 1) -> bool:
    """Count mounted/removed widgets; mark dirty at WIDGET_CHURN_DIRTY.

    Returns True only on the clean->dirty transition (for timer arming).
    """
    global _churn
    if _dirty:
        return False
    _churn += n
    if _churn >= WIDGET_CHURN_DIRTY:
        return mark_dirty()
    return False


def on_chat_switch() -> None:
    """Unfreeze the heap so the closed chat can be freed by the next collect."""
    global _frozen
    if _frozen:
        gc.unfreeze()
        _frozen = False


def maybe_collect(*, busy: bool = False) -> bool:
    """Collect + freeze the heap when idle and dirty.

    Returns True when a collection ran (which clears the dirty flag and the
    widget churn counter).  Never runs while ``busy`` (active scroll,
    typing, playback, modal, send), before IDLE_SECONDS of quiet, or when
    nothing changed since the last collect.  A frozen heap is unfrozen
    first so the collection frees what died while frozen; objects created
    after the freeze stay in the normal generations.
    """
    global _frozen, _dirty, _churn
    if not _installed or busy or not _dirty:
        return False
    now = time.monotonic()
    if now - _last_input < IDLE_SECONDS:
        return False
    if _frozen:
        gc.unfreeze()
        _frozen = False
    gc.collect()
    gc.freeze()
    _frozen = True
    _dirty = False
    _churn = 0
    return True


def restore() -> None:
    """Unfreeze the heap and restore the interpreter's GC defaults."""
    global _installed, _saved_threshold, _frozen, _dirty, _churn
    if _frozen:
        gc.unfreeze()
        _frozen = False
    if _installed and _saved_threshold is not None:
        gc.set_threshold(*_saved_threshold)
    _installed = False
    _saved_threshold = None
    _dirty = False
    _churn = 0
