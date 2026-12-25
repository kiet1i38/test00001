"""Message times: local clock, day separators and same-sender runs."""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest

from m_tui.app import MessageWidget, MessengerApp
from m_tui.message_times import (
    GROUP_GAP_MS,
    MessageTiming,
    day_label,
    local_day,
    local_time_text,
    message_timings,
    sender_line,
)
from m_tui.models import Conversation, Message

# Fixed local instants: 09:00 on 2 January 2024 and 10:00 the next day.
DAY_ONE = int(datetime(2024, 1, 2, 9, 0).timestamp() * 1000)
DAY_TWO = int(datetime(2024, 1, 3, 10, 0).timestamp() * 1000)


# -- pure helpers ----------------------------------------------------------


def test_unknown_timestamps_render_nothing_and_keep_the_sender() -> None:
    assert local_time_text(0) == ""
    assert local_day(0) is None
    assert day_label(0) == ""
    timings = message_timings([Message("Ann", "a"), Message("Ann", "b")])
    assert timings == [
        MessageTiming(time_text="", date_separator="", show_sender=True),
        MessageTiming(time_text="", date_separator="", show_sender=True),
    ]


def test_local_clock_and_day_labels_use_the_local_timezone() -> None:
    assert local_time_text(DAY_ONE) == "09:00"
    assert local_day(DAY_ONE) == datetime(2024, 1, 2).date()
    assert day_label(DAY_ONE, now_ms=DAY_TWO) == "Yesterday"
    assert day_label(DAY_TWO, now_ms=DAY_TWO) == "Today"
    # Far enough away, the label is the absolute local date.
    later = int(datetime(2024, 6, 1, 12, 0).timestamp() * 1000)
    assert day_label(DAY_ONE, now_ms=later) == "Tue 02 Jan 2024"


def test_same_sender_within_the_gap_shares_one_name() -> None:
    messages = [
        Message("Ann", "one", id="1", timestamp_ms=DAY_ONE),
        Message("Ann", "two", id="2", timestamp_ms=DAY_ONE + 30_000),
        Message("Ann", "three", id="3", timestamp_ms=DAY_ONE + GROUP_GAP_MS),
    ]
    timings = message_timings(messages)
    assert [timing.show_sender for timing in timings] == [True, False, False]
    assert [timing.time_text for timing in timings] == ["09:00", "09:00", "09:05"]
    assert [timing.date_separator for timing in timings] == ["Tue 02 Jan 2024", "", ""]


def test_long_gap_sender_change_and_new_day_each_open_a_run() -> None:
    messages = [
        Message("Ann", "one", id="1", timestamp_ms=DAY_ONE),
        Message("Ann", "two", id="2", timestamp_ms=DAY_ONE + GROUP_GAP_MS + 1),
        Message("You", "three", id="3", timestamp_ms=DAY_ONE + GROUP_GAP_MS + 2),
        Message("You", "four", id="4", timestamp_ms=DAY_TWO),
    ]
    timings = message_timings(messages)
    assert [timing.show_sender for timing in timings] == [True, True, True, True]
    assert [timing.date_separator for timing in timings] == [
        "Tue 02 Jan 2024",
        "",
        "",
        "Wed 03 Jan 2024",
    ]


def test_out_of_order_stamps_never_join_a_run() -> None:
    messages = [
        Message("Ann", "late", id="1", timestamp_ms=DAY_ONE + 60_000),
        Message("Ann", "early", id="2", timestamp_ms=DAY_ONE),
    ]
    timings = message_timings(messages)
    assert [timing.show_sender for timing in timings] == [True, True]
    # Each row still carries its own clock, even out of order.
    assert [timing.time_text for timing in timings] == ["09:01", "09:00"]


def test_from_me_splits_a_run_with_the_same_sender_label() -> None:
    messages = [
        Message("Ann", "theirs", id="1", timestamp_ms=DAY_ONE),
        Message("Ann", "mine", id="2", from_me=True, timestamp_ms=DAY_ONE + 1_000),
        Message(
            "You", "mine again", id="3", from_me=True, timestamp_ms=DAY_ONE + 2_000
        ),
    ]
    assert [timing.show_sender for timing in message_timings(messages)] == [
        True,
        True,
        True,
    ]


def test_album_parts_of_one_message_keep_their_name() -> None:
    messages = [
        Message("Ann", "files", id="a", attachment_id="f1", timestamp_ms=DAY_ONE),
        Message("Ann", "files", id="a", attachment_id="f2", timestamp_ms=DAY_ONE),
    ]
    assert [timing.show_sender for timing in message_timings(messages)] == [True, True]
    assert [timing.date_separator for timing in message_timings(messages)] == [
        "Tue 02 Jan 2024",
        "",
    ]


def test_sender_line_shows_the_name_before_the_local_time() -> None:
    message = Message("Ann", "hi", id="1", timestamp_ms=DAY_ONE)
    assert sender_line(message, time_text="09:00").plain == "Ann  09:00"
    assert sender_line(Message("You", "hi"), time_text="09:00").plain == "You  09:00"
    assert sender_line(message).plain == "Ann"


def test_continuation_row_keeps_the_time_and_drops_only_the_name() -> None:
    message = Message("Ann", "hi", id="1", timestamp_ms=DAY_ONE)
    line = sender_line(message, time_text="09:00", show_sender=False)
    assert line.plain == "09:00"
    # A continuation row without a clock is only possible when the stamp is
    # unknown, and grouping never happens then.
    assert sender_line(message, show_sender=False).plain == ""


# -- app rendering ---------------------------------------------------------


class _Backend:
    """Small backend holding one thread's rows."""

    def __init__(self, rows: list[Message]) -> None:
        self.rows = rows

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def conversations(self) -> list[Conversation]:
        return [Conversation("t1", "Ann", "x")]

    async def messages(self, thread_id: str) -> list[Message]:
        return list(self.rows)

    async def send(self, thread_id: str, text: str) -> None:
        pass

    async def reply(self, thread_id: str, message_id: str, text: str) -> None:
        pass

    async def react(self, thread_id: str, message_id: str, emoji: str) -> None:
        pass

    async def unsend(self, thread_id: str, message_id: str) -> None:
        pass


def _app(backend: _Backend) -> MessengerApp:
    app = MessengerApp(  # type: ignore[arg-type]
        backend, demo=True, inline_audio_output="null"
    )
    app.AUTO_REFRESH_SECONDS = 60.0
    return app


def _widget(app: MessengerApp, message_id: str) -> MessageWidget | None:
    return app._resources._message_widgets.get((message_id, "", 0))


def _row_text(app: MessengerApp, message_id: str, selector: str) -> str:
    widget = _widget(app, message_id)
    if widget is None:
        return ""
    rows = list(widget.query(selector))
    if not rows:
        return ""
    content = rows[0].content
    return content.plain if hasattr(content, "plain") else str(content)


def _line_text(app: MessengerApp, message_id: str) -> str:
    return _row_text(app, message_id, ".message-line")


def _separator_text(app: MessengerApp, message_id: str) -> str:
    return _row_text(app, message_id, ".date-separator")


async def _until(pilot, predicate, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause(0.02)
            await asyncio.sleep(0.005)


async def _open(app: MessengerApp, pilot, count: int) -> None:
    await pilot.pause(0.1)
    await app._open_conversation("t1")
    await _until(
        pilot,
        lambda: app._conversation_state.rendered_thread_id == "t1"
        and len(app._current_messages) == count,
    )
    for _ in range(4):
        await pilot.pause(0.02)


def _sample_rows() -> list[Message]:
    return [
        Message("Ann", "first", id="m1", timestamp_ms=DAY_ONE),
        Message("Ann", "second", id="m2", timestamp_ms=DAY_ONE + 30_000),
        Message("You", "third", id="m3", timestamp_ms=DAY_ONE + 60_000),
        Message("Ann", "fourth", id="m4", timestamp_ms=DAY_TWO),
    ]


@pytest.mark.asyncio
async def test_rows_show_one_name_per_run_and_a_day_separator(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    app = _app(_Backend(_sample_rows()))
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot, 4)

        assert _line_text(app, "m1") == "Ann  09:00  first"
        assert _line_text(app, "m2") == "09:00  second"
        assert _line_text(app, "m3") == "You  09:01  third"
        assert _line_text(app, "m4") == "Ann  10:00  fourth"

        assert _separator_text(app, "m1") == "Tue 02 Jan 2024"
        assert _separator_text(app, "m2") == ""
        assert _separator_text(app, "m3") == ""
        assert _separator_text(app, "m4") == "Wed 03 Jan 2024"

        assert _widget(app, "m1").has_class("-continuation") is False
        assert _widget(app, "m2").has_class("-continuation") is True


@pytest.mark.asyncio
async def test_appended_message_joins_the_open_run(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = _Backend(_sample_rows()[:2])
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot, 2)
        assert _line_text(app, "m2") == "09:00  second"

        backend.rows = backend.rows + [
            Message("Ann", "later", id="m3", timestamp_ms=DAY_ONE + 60_000)
        ]
        await app._load_messages("t1", preserve_scroll=True)
        await _until(
            pilot,
            lambda: any(key[0] == "m3" for key in app._resources._message_widgets),
        )
        for _ in range(4):
            await pilot.pause(0.02)
        assert _line_text(app, "m3") == "09:01  later"
        assert _separator_text(app, "m3") == ""


@pytest.mark.asyncio
async def test_prepended_message_regroups_the_first_row(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    backend = _Backend(_sample_rows()[:2])
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot, 2)
        assert _line_text(app, "m1") == "Ann  09:00  first"

        backend.rows = [
            Message("Ann", "earlier", id="m0", timestamp_ms=DAY_ONE - 30_000)
        ] + backend.rows
        await app._load_messages("t1", preserve_scroll=True)
        await _until(
            pilot,
            lambda: any(key[0] == "m0" for key in app._resources._message_widgets),
        )
        for _ in range(4):
            await pilot.pause(0.02)

        assert _separator_text(app, "m0") == "Tue 02 Jan 2024"
        assert _line_text(app, "m0") == "Ann  08:59  earlier"
        assert _separator_text(app, "m1") == ""
        assert _line_text(app, "m1") == "09:00  first"
