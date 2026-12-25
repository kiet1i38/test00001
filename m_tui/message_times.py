"""Local send times, day separators and same-sender runs for message rows.

Every message carries an absolute ``timestamp_ms``.  Each row shows that
moment in local time, each day opens with a separator row, and the sender
name is printed once per run of consecutive messages from the same person.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Sequence

from rich.text import Text

from .models import Message

# Two messages from the same sender sent within this many milliseconds share
# one sender line; a longer pause starts a new run.
GROUP_GAP_MS = 5 * 60 * 1000

TIME_FORMAT = "%H:%M"
DAY_FORMAT = "%a %d %b %Y"

TIME_STYLE = "dim #86aeb2"
SEPARATOR_STYLE = "dim #86aeb2"

_ME_STYLE = "bold #5eead4"
_OTHER_STYLE = "bold #f0abfc"


@dataclass(frozen=True)
class MessageTiming:
    """What one row shows about when it was sent and who leads its run."""

    time_text: str = ""
    date_separator: str = ""
    show_sender: bool = True


def _local_moment(timestamp_ms: int) -> datetime | None:
    """The send instant in local time, or None when it is unknown."""
    if timestamp_ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(timestamp_ms / 1000)
    except (OverflowError, OSError, ValueError):
        return None


def local_time_text(timestamp_ms: int) -> str:
    """``HH:MM`` in local time, or "" when the send time is unknown."""
    moment = _local_moment(timestamp_ms)
    return moment.strftime(TIME_FORMAT) if moment is not None else ""


def local_day(timestamp_ms: int) -> date | None:
    """The local calendar day of a send instant, or None when unknown."""
    moment = _local_moment(timestamp_ms)
    return moment.date() if moment is not None else None


def day_label(timestamp_ms: int, *, now_ms: int | None = None) -> str:
    """``Today``/``Yesterday`` in local time, else an absolute date."""
    day = local_day(timestamp_ms)
    if day is None:
        return ""
    today = local_day(int(time.time() * 1000) if now_ms is None else now_ms)
    if today is not None:
        if day == today:
            return "Today"
        if day == today - timedelta(days=1):
            return "Yesterday"
    return day.strftime(DAY_FORMAT)


def _run_key(message: Message) -> tuple[str, bool]:
    """Who wrote the message, as the run sees it.

    The sender label alone is not enough: a message I sent and one from a
    contact with the same label must never share a sender line.
    """
    return (str(message.sender), bool(message.from_me))


def _same_run(
    previous: Message,
    current: Message,
    previous_day: date,
    current_day: date,
    gap_ms: int,
) -> bool:
    """True when ``current`` continues the run opened by ``previous``."""
    if _run_key(previous) != _run_key(current):
        return False
    previous_id = str(previous.id)
    if previous_id and previous_id == str(current.id):
        # Two parts of one message (an album): each part names its sender,
        # because nothing was said twice.
        return False
    if previous_day != current_day:
        return False
    # A stamp older than the row above it is out of order, not a gap: the
    # row still shows its own time but opens a run of its own.
    elapsed = current.timestamp_ms - previous.timestamp_ms
    return 0 <= elapsed <= gap_ms


def message_timings(
    messages: Sequence[Message],
    *,
    now_ms: int | None = None,
    gap_ms: int = GROUP_GAP_MS,
) -> list[MessageTiming]:
    """One :class:`MessageTiming` per message, in the same order."""
    now = int(time.time() * 1000) if now_ms is None else now_ms
    timings: list[MessageTiming] = []
    previous: Message | None = None
    previous_day: date | None = None
    for message in messages:
        day = local_day(message.timestamp_ms)
        separator = ""
        if day is not None and day != previous_day:
            separator = day_label(message.timestamp_ms, now_ms=now)
        show_sender = True
        if previous is not None and day is not None and previous_day is not None:
            show_sender = not _same_run(
                previous, message, previous_day, day, gap_ms
            )
        timings.append(
            MessageTiming(
                time_text=local_time_text(message.timestamp_ms),
                date_separator=separator,
                show_sender=show_sender,
            )
        )
        previous = message
        if day is not None:
            previous_day = day
    return timings


def sender_line(
    message: Message, *, show_sender: bool = True, time_text: str = ""
) -> Text:
    """The bold sender name and dim local time that open a message row.

    Every row carries its own ``HH:MM``; a continuation row drops only the
    name, so a media-only row is never left blank.
    """
    line = Text()
    mine = bool(message.from_me) or str(message.sender) == "You"
    if show_sender:
        line.append(str(message.sender), style=_ME_STYLE if mine else _OTHER_STYLE)
        if time_text:
            line.append("  ")
    if time_text:
        line.append(time_text, style=TIME_STYLE)
    return line
