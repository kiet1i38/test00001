"""Tests for opening a received view-once photo from the TUI.

Everything here is invented: the fake backend serves label messages and the
one picture the helper would return.  The picture carries a unique marker so
the tests can prove it never reaches a file, the media cache or a repr.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import io
from pathlib import Path

import pytest
from PIL import Image as PILImage
from PIL import PngImagePlugin
from textual.widgets import Button, Static

from m_tui import view_once as view_once_flow
from m_tui.app import MessengerApp
from m_tui.media import MediaError, media_cache_dir
from m_tui.models import BackendError, Conversation, HistoryResult, Message, ViewOnceImage
from m_tui.protocol import ProtocolError
from m_tui.view_once import (
    ALREADY_OPENED_TEXT,
    CANCELLED_TEXT,
    CLOSED_TEXT,
    COULD_NOT_DISPLAY_TEXT,
    COULD_NOT_SHOW_TEXT,
    MESSENGER_ONLY_TEXT,
    OPENING_TEXT,
    REPLAY_PHOTO_LABEL,
    REPLAY_PHOTO_OPENED_LABEL,
    REPLAY_PHOTO_PRESS_LABEL,
    VIEW_ONCE_PHOTO_LABEL,
    VIEW_ONCE_PHOTO_OPENED_LABEL,
    VIEW_ONCE_PHOTO_PRESS_LABEL,
    ViewOnceConfirmDialog,
    decode_view_once_image,
    photo_open_mode,
)
from m_tui.view_once_viewer import FOOTER_TEXT, ViewOnceViewer

PICTURE_MARKER = b"VIEWONCE-TEST-PICTURE"


# ----------------------------------------------------------------------
# Invented data
# ----------------------------------------------------------------------


def _picture(size: tuple[int, int] = (96, 72), color=(30, 140, 200)) -> bytes:
    """A valid PNG whose tEXt chunk carries the marker verbatim."""
    info = PngImagePlugin.PngInfo()
    info.add_text("Comment", PICTURE_MARKER.decode())
    buffer = io.BytesIO()
    PILImage.new("RGB", size, color).save(buffer, format="PNG", pnginfo=info)
    return buffer.getvalue()


def _label(
    message_id: str,
    text: str = VIEW_ONCE_PHOTO_LABEL,
    *,
    sender: str = "Ann",
    view_once: str = "available",
) -> Message:
    return Message(sender=sender, text=text, id=message_id, view_once=view_once)


class _Backend:
    """Fake backend that enforces once/twice like the helper does."""

    def __init__(self, threads: dict[str, list[Message]]) -> None:
        self.threads = threads
        self.calls: list[tuple[str, str]] = []
        self.picture = _picture()
        self.mime = "image/png"
        self.gate: asyncio.Event | None = None
        self.error: Exception | None = None
        self.replays: dict[str, int] = {}
        self.message_loads: list[str] = []

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def conversations(self) -> list[Conversation]:
        return [Conversation(t, t.upper(), "") for t in self.threads]

    async def messages(self, thread_id: str) -> list[Message]:
        self.message_loads.append(thread_id)
        return copy.deepcopy(self.threads.get(thread_id, []))

    async def send(self, thread_id: str, text: str) -> None:
        pass

    async def reply(self, thread_id: str, message_id: str, text: str) -> None:
        pass

    async def react(self, thread_id: str, message_id: str, emoji: str) -> None:
        pass

    async def unsend(self, thread_id: str, message_id: str) -> None:
        pass

    async def send_attachment(
        self, thread_id: str, path: str, *, image: bool
    ) -> None:
        pass

    async def download(self, thread_id: str, attachment_id: str, path: str) -> None:
        pass

    async def load_history(self, thread_id: str) -> HistoryResult:
        return HistoryResult(status="end")

    async def restore_history(self, pin: str | None = None):
        from m_tui.models import RestoreResult

        return RestoreResult(status="done")

    async def open_view_once(self, thread_id: str, message_id: str) -> ViewOnceImage:
        self.calls.append((thread_id, message_id))
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        message = next(m for m in self.threads[thread_id] if m.id == message_id)
        replay = message.text == REPLAY_PHOTO_LABEL
        left = self.replays.get(message_id, 2 if replay else 1) - 1
        self.replays[message_id] = left
        if left <= 0:
            message.view_once = "opened"
            message.text = (
                REPLAY_PHOTO_OPENED_LABEL if replay else VIEW_ONCE_PHOTO_OPENED_LABEL
            )
        return ViewOnceImage(
            image=self.picture, mime=self.mime, replays_left=max(0, left)
        )


def _app(backend: _Backend) -> MessengerApp:
    app = MessengerApp(backend, demo=True, inline_audio_output="null")
    app.AUTO_REFRESH_SECONDS = 60.0
    return app


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------


async def _until(pilot, predicate, timeout: float = 10.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause(0.02)
            await asyncio.sleep(0.005)


def _plain(static: Static) -> str:
    content = static.content
    return getattr(content, "plain", None) or str(content)


def _status(app: MessengerApp) -> str:
    return _plain(app.query_one("#status", Static))


def _shortcuts(app: MessengerApp) -> str:
    return _plain(app.query_one("#shortcuts", Static))


def _row_text(app: MessengerApp, message_id: str) -> str:
    """The sender line a plain message row currently shows, "" before layout."""
    widget = app._resources._message_widgets.get((message_id, "", 0))
    lines = [child for child in widget.query(".message-line")] if widget else []
    return _plain(lines[0]) if lines else ""


async def _row(app: MessengerApp, pilot, message_id: str) -> str:
    await _until(pilot, lambda: bool(_row_text(app, message_id)))
    return _row_text(app, message_id)


def _reply_bar(app: MessengerApp) -> str:
    return _plain(app.query_one("#reply-bar", Static))


async def _open(app: MessengerApp, pilot, thread: str = "t1") -> None:
    await pilot.pause(0.05)
    await app._open_conversation(thread)
    await _until(pilot, lambda: app._conversation_state.rendered_thread_id == thread)


async def _select_latest(app: MessengerApp, pilot) -> str:
    messages = app._current_messages
    target = messages[-1].id
    await pilot.press("up")
    await _until(pilot, lambda: app._selection_state.message_cursor_id == target)
    return target


async def _press_o(app: MessengerApp, pilot) -> None:
    await pilot.press("o")
    await pilot.pause(0.05)


async def _confirm(app: MessengerApp, pilot) -> None:
    await _until(pilot, lambda: isinstance(app.screen, ViewOnceConfirmDialog))
    await pilot.press("tab")
    await pilot.pause(0.02)
    assert app.focused is not None and app.focused.id == "confirm"
    await pilot.press("enter")
    await pilot.pause(0.05)


async def _wait_viewer(app: MessengerApp, pilot) -> ViewOnceViewer:
    await _until(pilot, lambda: isinstance(app.screen, ViewOnceViewer))
    await pilot.pause(0.1)
    return app.screen


# ----------------------------------------------------------------------
# The confirmation dialog
# ----------------------------------------------------------------------


async def test_cancel_sends_nothing_and_keeps_the_chat() -> None:
    backend = _Backend({"t1": [_label("m1")]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)

        await _press_o(app, pilot)
        await _until(pilot, lambda: isinstance(app.screen, ViewOnceConfirmDialog))
        dialog = app.screen
        body = _plain(dialog.query_one("#view-once-body", Static))
        assert body == "You can open it once. Ann will be told you opened it."
        assert backend.calls == []
        assert dialog.query_one("#cancel", Button).has_focus

        await pilot.press("escape")
        await pilot.pause(0.05)
        assert app.screen is not dialog
        assert _status(app) == CANCELLED_TEXT
        assert backend.calls == []
        assert app._current_messages[-1].text == VIEW_ONCE_PHOTO_LABEL


async def test_enter_on_the_default_cancel_button_sends_nothing() -> None:
    backend = _Backend({"t1": [_label("m1")]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)
        await _press_o(app, pilot)
        await _until(pilot, lambda: isinstance(app.screen, ViewOnceConfirmDialog))

        await pilot.press("enter")
        await pilot.pause(0.05)

        assert backend.calls == []
        assert _status(app) == CANCELLED_TEXT


async def test_nothing_is_requested_before_the_confirmation() -> None:
    backend = _Backend({"t1": [_label("m1")]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)

        await _press_o(app, pilot)
        await _until(pilot, lambda: isinstance(app.screen, ViewOnceConfirmDialog))
        for _ in range(5):
            await pilot.pause(0.02)
        assert backend.calls == []


async def test_double_enter_makes_exactly_one_request() -> None:
    backend = _Backend({"t1": [_label("m1")]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)
        await _press_o(app, pilot)
        await _until(pilot, lambda: isinstance(app.screen, ViewOnceConfirmDialog))
        await pilot.press("tab")
        await pilot.pause(0.02)

        # Two Enters in a row: the second must not open a second dialog, send
        # a second request, or queue another open.  It may land on the
        # freshly opened viewer, which closes on Enter.
        await pilot.press("enter", "enter")
        await _until(pilot, lambda: backend.calls)
        await _until(
            pilot,
            lambda: not isinstance(app.screen, ViewOnceViewer)
            or app.screen._image is not None,
        )
        await pilot.pause(0.2)
        if isinstance(app.screen, ViewOnceViewer):
            await pilot.press("escape")
            await pilot.pause(0.2)

        assert backend.calls == [("t1", "m1")]
        assert not isinstance(app.screen, ViewOnceConfirmDialog)
        assert not isinstance(app.screen, ViewOnceViewer)


async def test_repeated_o_while_opening_makes_one_request() -> None:
    backend = _Backend({"t1": [_label("m1")]})
    backend.gate = asyncio.Event()
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)
        await _press_o(app, pilot)
        await _confirm(app, pilot)
        await _until(pilot, lambda: backend.calls)
        assert _status(app) == OPENING_TEXT

        for _ in range(3):
            await pilot.press("o")
            await pilot.pause(0.02)
        assert len(backend.calls) == 1

        backend.gate.set()
        await _wait_viewer(app, pilot)
        assert len(backend.calls) == 1


# ----------------------------------------------------------------------
# Showing and closing
# ----------------------------------------------------------------------


async def test_confirm_shows_the_picture_then_closes_cleanly() -> None:
    backend = _Backend({"t1": [_label("m1")]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)
        await _press_o(app, pilot)
        await _confirm(app, pilot)
        viewer = await _wait_viewer(app, pilot)

        assert backend.calls == [("t1", "m1")]
        assert _plain(viewer.query_one("#view-once-footer", Static)) == FOOTER_TEXT
        widget = viewer._image_widget
        assert widget is not None and widget._image is not None
        assert widget.region.width > 0 and widget.region.height > 0

        await pilot.press("escape")
        await pilot.pause(0.2)

        assert not isinstance(app.screen, ViewOnceViewer)
        assert _status(app) == CLOSED_TEXT
        assert viewer._image is None and viewer._image_widget is None
        assert widget._image is None and widget._renderable is None
        assert app._current_messages[-1].text == VIEW_ONCE_PHOTO_OPENED_LABEL
        assert app._current_messages[-1].view_once == "opened"


@pytest.mark.parametrize("key", ["escape", "q", "o", "enter"])
async def test_each_key_closes_the_viewer(key: str) -> None:
    backend = _Backend({"t1": [_label("m1")]})
    app = _app(backend)
    async with app.run_test(size=(90, 30)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)
        await _press_o(app, pilot)
        await _confirm(app, pilot)
        await _wait_viewer(app, pilot)

        await pilot.press(key)
        await pilot.pause(0.2)

        assert not isinstance(app.screen, ViewOnceViewer)
        assert _status(app) == CLOSED_TEXT


async def test_click_outside_the_picture_closes_the_viewer() -> None:
    backend = _Backend({"t1": [_label("m1")]})
    app = _app(backend)
    async with app.run_test(size=(90, 30)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)
        await _press_o(app, pilot)
        await _confirm(app, pilot)
        viewer = await _wait_viewer(app, pilot)

        # With the picture centred there is always a blank corner to click.
        assert not viewer._click_inside_picture(0, 0)
        await pilot.click(offset=(0, 0))
        await pilot.pause(0.2)

        assert not isinstance(app.screen, ViewOnceViewer)
        assert viewer._image is None


async def test_a_click_on_the_picture_stays_open() -> None:
    backend = _Backend({"t1": [_label("m1")]})
    app = _app(backend)
    async with app.run_test(size=(90, 30)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)
        await _press_o(app, pilot)
        await _confirm(app, pilot)
        viewer = await _wait_viewer(app, pilot)
        widget = viewer._image_widget
        assert widget is not None
        region = widget.region
        x, y = region.x + region.width // 2, region.y + region.height // 2
        assert viewer._click_inside_picture(x, y)
        await pilot.click(offset=(x, y))
        await pilot.pause(0.2)
        assert isinstance(app.screen, ViewOnceViewer)
        assert viewer._image is not None


@pytest.mark.parametrize("size", [(40, 14), (20, 8)])
async def test_viewer_fits_small_and_narrow_terminals(size) -> None:
    backend = _Backend({"t1": [_label("m1")]})
    app = _app(backend)
    async with app.run_test(size=size) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)
        await _press_o(app, pilot)
        await _confirm(app, pilot)
        viewer = await _wait_viewer(app, pilot)

        widget = viewer._image_widget
        assert widget is not None
        region = widget.region
        footer = viewer.query_one("#view-once-footer", Static)
        assert region.width >= 1 and region.height >= 1
        assert region.right <= size[0] and region.bottom <= size[1]
        assert footer.region.height == 1
        assert footer.region.bottom <= size[1]

        await pilot.press("escape")
        await pilot.pause(0.2)
        assert not isinstance(app.screen, ViewOnceViewer)


# ----------------------------------------------------------------------
# Nothing is kept
# ----------------------------------------------------------------------


async def test_the_picture_is_not_kept_anywhere(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "home"
    scratch = tmp_path / "tmp"
    home.mkdir()
    scratch.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    monkeypatch.setenv("TMPDIR", str(scratch))
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    backend = _Backend({"t1": [_label("m1")]})
    app = _app(backend)
    async with app.run_test(size=(90, 30)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)
        await _press_o(app, pilot)
        await _confirm(app, pilot)
        viewer = await _wait_viewer(app, pilot)
        widget = viewer._image_widget
        assert widget is not None and widget._image is not None
        assert widget._image.size[0] > 0

        await pilot.press("q")
        await pilot.pause(0.2)

    # No decoded picture is still referenced by the app or the closed screen.
    assert viewer._image is None and viewer._image_widget is None
    assert widget._image is None and widget._renderable is None
    assert not any(
        isinstance(value, PILImage.Image) for value in vars(app).values()
    )
    state = view_once_flow.state_for(app)
    assert state.busy is False
    assert all(isinstance(left, int) for left in state.replays.values())

    # The picture never reached a file, a temp file or the media cache.
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert PICTURE_MARKER not in path.read_bytes(), path
    cache = media_cache_dir()
    if cache.is_dir():
        assert list(cache.iterdir()) == []


async def test_picture_bytes_stay_out_of_reprs_and_errors() -> None:
    backend = _Backend({"t1": [_label("m1")]})
    app = _app(backend)
    async with app.run_test(size=(90, 30)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)
        await _press_o(app, pilot)
        await _confirm(app, pilot)
        viewer = await _wait_viewer(app, pilot)
        encoded = base64.b64encode(_picture()).decode()
        assert base64.b64decode(encoded) == backend.picture
        for text in (repr(viewer), repr(viewer._image_widget), str(viewer)):
            assert PICTURE_MARKER.decode() not in text
        await pilot.press("escape")
        await pilot.pause(0.2)

    result = ViewOnceImage(image=backend.picture, mime="image/png", replays_left=0)
    assert PICTURE_MARKER.decode() not in repr(result)


# ----------------------------------------------------------------------
# Replay photos
# ----------------------------------------------------------------------


async def test_replay_photo_opens_exactly_twice() -> None:
    backend = _Backend({"t1": [_label("m1", REPLAY_PHOTO_LABEL)]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)

        await _press_o(app, pilot)
        await _until(pilot, lambda: isinstance(app.screen, ViewOnceConfirmDialog))
        body = _plain(app.screen.query_one("#view-once-body", Static))
        # Nothing was opened yet in this session, so the count is unknown.
        assert body == "This photo allows a replay. Ann will be told you opened it."
        await pilot.press("tab")
        await pilot.pause(0.02)
        await pilot.press("enter")
        viewer = await _wait_viewer(app, pilot)
        assert "1 more view left" in _plain(
            viewer.query_one("#view-once-footer", Static)
        )
        await pilot.press("escape")
        await pilot.pause(0.2)
        # A replay photo stays available after its first opening.
        assert app._current_messages[-1].text == REPLAY_PHOTO_LABEL
        assert app._current_messages[-1].view_once == "available"

        await _press_o(app, pilot)
        await _until(pilot, lambda: isinstance(app.screen, ViewOnceConfirmDialog))
        body = _plain(app.screen.query_one("#view-once-body", Static))
        assert body == "You can open it once. Ann will be told you opened it."
        await pilot.press("tab")
        await pilot.pause(0.02)
        await pilot.press("enter")
        viewer = await _wait_viewer(app, pilot)
        assert _plain(viewer.query_one("#view-once-footer", Static)).endswith(
            "last view"
        )
        await pilot.press("escape")
        await pilot.pause(0.2)
        assert app._current_messages[-1].text == REPLAY_PHOTO_OPENED_LABEL
        assert app._current_messages[-1].view_once == "opened"

        await _select_latest(app, pilot)
        await _press_o(app, pilot)
        await pilot.pause(0.05)
        assert _status(app) == ALREADY_OPENED_TEXT
        assert len(backend.calls) == 2


async def test_a_known_replay_count_is_still_promised() -> None:
    backend = _Backend({"t1": [_label("m1", REPLAY_PHOTO_LABEL)]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        # This session saw a photo that keeps two more openings.
        view_once_flow.state_for(app).replays[("t1", "m1")] = 2
        await _open(app, pilot)
        await _select_latest(app, pilot)
        await _press_o(app, pilot)
        await _until(pilot, lambda: isinstance(app.screen, ViewOnceConfirmDialog))
        body = _plain(app.screen.query_one("#view-once-body", Static))
        assert body == "You can open it once more after this. Ann will be told you opened it."

        await pilot.press("escape")
        await pilot.pause(0.05)
        assert backend.calls == []


# ----------------------------------------------------------------------
# What the row shows
# ----------------------------------------------------------------------


async def test_row_says_o_opens_it_while_the_helper_can() -> None:
    backend = _Backend({"t1": [_label("m1")]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)

        assert (await _row(app, pilot, "m1")).endswith(VIEW_ONCE_PHOTO_PRESS_LABEL)
        # Only the display changes: the helper's text is what code compares.
        assert app._current_messages[-1].text == VIEW_ONCE_PHOTO_LABEL
        assert photo_open_mode(app._current_messages[-1]) == view_once_flow.MODE_AVAILABLE


async def test_replay_row_says_o_opens_it() -> None:
    backend = _Backend({"t1": [_label("m1", REPLAY_PHOTO_LABEL)]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)

        assert (await _row(app, pilot, "m1")).endswith(REPLAY_PHOTO_PRESS_LABEL)
        assert app._current_messages[-1].text == REPLAY_PHOTO_LABEL


async def test_a_label_the_helper_cannot_open_keeps_its_wording() -> None:
    backend = _Backend(
        {"t1": [_label("m1", view_once=""), _label("m2", REPLAY_PHOTO_LABEL, view_once="")]}
    )
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)

        assert (await _row(app, pilot, "m1")).endswith(VIEW_ONCE_PHOTO_LABEL)
        assert (await _row(app, pilot, "m2")).endswith(REPLAY_PHOTO_LABEL)


async def test_copy_takes_the_displayed_row_text() -> None:
    backend = _Backend({"t1": [_label("m1")]})
    app = _app(backend)
    copied: list[str] = []
    app.copy_to_clipboard = copied.append  # type: ignore[method-assign]
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)

        displayed = await _row(app, pilot, "m1")
        await pilot.press("c")
        await pilot.pause(0.05)

        # "c" copies the text the row shows, without the sender prefix.
        assert copied == [VIEW_ONCE_PHOTO_PRESS_LABEL]
        assert VIEW_ONCE_PHOTO_PRESS_LABEL in displayed


async def test_the_reply_quote_uses_the_displayed_label() -> None:
    backend = _Backend({"t1": [_label("m1")]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)

        await pilot.press("r")
        await _until(pilot, lambda: app._composer_state.reply_target is not None)
        await pilot.pause(0.05)

        assert _reply_bar(app).endswith(VIEW_ONCE_PHOTO_PRESS_LABEL)


async def test_the_row_redraws_when_the_photo_is_opened() -> None:
    backend = _Backend({"t1": [_label("m1")]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)
        assert (await _row(app, pilot, "m1")).endswith(VIEW_ONCE_PHOTO_PRESS_LABEL)

        await _press_o(app, pilot)
        await _confirm(app, pilot)
        await _wait_viewer(app, pilot)
        await pilot.press("escape")
        await _until(
            pilot, lambda: _row_text(app, "m1").endswith(VIEW_ONCE_PHOTO_OPENED_LABEL)
        )
        assert app._current_messages[-1].view_once == "opened"


async def test_the_row_redraws_when_the_picture_goes_away() -> None:
    backend = _Backend({"t1": [_label("m1")]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)
        assert VIEW_ONCE_PHOTO_PRESS_LABEL in await _row(app, pilot, "m1")

        # The helper no longer holds a picture for it.
        backend.threads["t1"][0].view_once = ""
        await app._load_messages("t1", preserve_scroll=True)
        await _until(
            pilot, lambda: VIEW_ONCE_PHOTO_PRESS_LABEL not in _row_text(app, "m1")
        )

        assert _row_text(app, "m1").endswith(VIEW_ONCE_PHOTO_LABEL)
        assert app._current_messages[-1].text == VIEW_ONCE_PHOTO_LABEL


# ----------------------------------------------------------------------
# Messages that cannot be opened
# ----------------------------------------------------------------------


async def test_an_opened_message_says_already_opened() -> None:
    backend = _Backend(
        {"t1": [_label("m1", VIEW_ONCE_PHOTO_OPENED_LABEL, view_once="opened")]}
    )
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)
        await _press_o(app, pilot)
        await pilot.pause(0.05)

        assert _status(app) == ALREADY_OPENED_TEXT
        assert backend.calls == []
        assert not isinstance(app.screen, ViewOnceConfirmDialog)


async def test_a_photo_label_without_available_is_messenger_only() -> None:
    backend = _Backend({"t1": [_label("m1", view_once="")]})
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)
        await _press_o(app, pilot)
        await pilot.pause(0.05)

        assert _status(app) == MESSENGER_ONLY_TEXT
        assert backend.calls == []
        assert not isinstance(app.screen, ViewOnceConfirmDialog)


async def test_a_view_once_video_label_is_left_to_the_existing_media_path() -> None:
    backend = _Backend(
        {"t1": [_label("m1", "[View-once message: open in Messenger]")]}
    )
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)
        await _press_o(app, pilot)
        await pilot.pause(0.05)

        assert backend.calls == []
        assert not isinstance(app.screen, ViewOnceConfirmDialog)


async def test_view_once_video_confirm_and_blocked() -> None:
    backend = _Backend(
        {
            "t1": [
                _label("m1", "[View-once video: open in Messenger]", view_once=""),
                _label("m2", "[View-once video: open in Messenger]", view_once="available"),
            ]
        }
    )
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)
        await _press_o(app, pilot)
        await _until(pilot, lambda: isinstance(app.screen, ViewOnceConfirmDialog))
        assert app.screen.video is True
        await pilot.press("escape")
        await _until(pilot, lambda: not isinstance(app.screen, ViewOnceConfirmDialog))
        assert backend.calls == []

        await pilot.press("up")
        await _until(pilot, lambda: app._selection_state.message_cursor_id == "m1")
        await _press_o(app, pilot)
        await pilot.pause(0.05)
        assert _status(app) == view_once_flow.MESSENGER_ONLY_VIDEO_TEXT
        assert backend.calls == []


async def test_shortcuts_offer_o_open_once_only_while_available() -> None:
    backend = _Backend(
        {
            "t1": [
                _label("m1"),
                _label("m2", VIEW_ONCE_PHOTO_OPENED_LABEL, view_once="opened"),
            ]
        }
    )
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await pilot.press("up")
        await _until(pilot, lambda: app._selection_state.message_cursor_id == "m2")
        assert "o open once" not in _shortcuts(app)

        await pilot.press("up")
        await _until(pilot, lambda: app._selection_state.message_cursor_id == "m1")
        assert "o open once" in _shortcuts(app)


# ----------------------------------------------------------------------
# Failures
# ----------------------------------------------------------------------


async def test_helper_error_text_is_shown_and_not_retried() -> None:
    backend = _Backend({"t1": [_label("m1")]})
    backend.error = BackendError(
        "Could not tell the sender, so the photo was not opened."
    )
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)
        await _press_o(app, pilot)
        await _confirm(app, pilot)
        await _until(pilot, lambda: backend.calls)
        await _until(
            pilot, lambda: "Could not tell the sender" in _status(app)
        )

        assert len(backend.calls) == 1
        assert not isinstance(app.screen, ViewOnceViewer)
        assert app._current_messages[-1].view_once == "available"


async def test_a_timeout_says_no_retry_was_attempted() -> None:
    backend = _Backend({"t1": [_label("m1")]})
    backend.error = ProtocolError(
        "timed out after 90s waiting for the 'open_view_once' response",
        timed_out=True,
    )
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)
        await _press_o(app, pilot)
        await _confirm(app, pilot)
        await _until(pilot, lambda: backend.calls)
        await _until(
            pilot, lambda: "No automatic retry was attempted." in _status(app)
        )

        assert len(backend.calls) == 1
        assert "90s" in _status(app)
        assert not isinstance(app.screen, ViewOnceViewer)


async def test_a_corrupt_picture_says_it_could_not_be_displayed() -> None:
    backend = _Backend({"t1": [_label("m1")]})
    backend.picture = b"this is not a picture"
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)
        await _press_o(app, pilot)
        await _confirm(app, pilot)
        await _until(pilot, lambda: backend.calls)
        await _until(pilot, lambda: _status(app) == COULD_NOT_DISPLAY_TEXT)

        assert not isinstance(app.screen, ViewOnceViewer)
        # The helper did open it, so the chat shows the opened label.
        assert app._current_messages[-1].text == VIEW_ONCE_PHOTO_OPENED_LABEL


async def test_a_wrong_mime_is_reported_as_undisplayable() -> None:
    backend = _Backend({"t1": [_label("m1")]})
    backend.mime = "image/jpeg"  # the bytes are a PNG
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)
        await _press_o(app, pilot)
        await _confirm(app, pilot)
        await _until(pilot, lambda: backend.calls)
        await _until(pilot, lambda: _status(app) == COULD_NOT_DISPLAY_TEXT)
        assert not isinstance(app.screen, ViewOnceViewer)


async def test_switching_chat_while_waiting_drops_the_picture() -> None:
    backend = _Backend({"t1": [_label("m1")], "t2": [Message(sender="Bo", text="hi", id="b1")]})
    backend.gate = asyncio.Event()
    app = _app(backend)

    statuses: list[str] = []
    original = app._set_status

    def record(message: str, **kwargs) -> None:
        statuses.append(message)
        original(message, **kwargs)

    app._set_status = record  # type: ignore[method-assign]

    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _select_latest(app, pilot)
        await _press_o(app, pilot)
        await _confirm(app, pilot)
        await _until(pilot, lambda: backend.calls)

        switch = asyncio.create_task(app._open_conversation("t2"))
        await _until(pilot, lambda: app._selected_id == "t2")

        backend.gate.set()
        await _until(pilot, lambda: COULD_NOT_SHOW_TEXT in statuses)
        await switch
        await pilot.pause(0.1)

        assert not isinstance(app.screen, ViewOnceViewer)
        assert app._selected_id == "t2"
        assert len(backend.calls) == 1
        assert app._view_once_state.busy is False


# ----------------------------------------------------------------------
# Decoding
# ----------------------------------------------------------------------


def test_decode_applies_exif_orientation() -> None:
    image = PILImage.new("RGB", (40, 20), "navy")
    exif = PILImage.Exif()
    exif[0x0112] = 6  # rotate 90 clockwise when displayed
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", exif=exif.tobytes())
    decoded = decode_view_once_image(buffer.getvalue(), "image/png")
    assert decoded.size == (20, 40)


def test_decode_rejects_a_declared_type_mismatch() -> None:
    with pytest.raises(MediaError, match="does not match"):
        decode_view_once_image(_picture(), "image/webp")


def test_decode_rejects_a_corrupt_picture() -> None:
    with pytest.raises(MediaError):
        decode_view_once_image(b"\x89PNG\r\n\x1a\nnope", "image/png")


def test_decode_rejects_too_many_pixels(monkeypatch) -> None:
    monkeypatch.setattr(view_once_flow, "MAX_IMAGE_PIXELS", 100)
    with pytest.raises(MediaError, match="too large"):
        decode_view_once_image(_picture((96, 72)), "image/png")


def test_decode_rejects_an_empty_picture() -> None:
    with pytest.raises(MediaError, match="empty"):
        decode_view_once_image(b"", "image/png")


def test_photo_open_mode_reads_the_label() -> None:
    assert photo_open_mode(_label("m1")) == view_once_flow.MODE_AVAILABLE
    assert photo_open_mode(_label("m1", view_once="")) == view_once_flow.MODE_BLOCKED
    opened = _label("m1", VIEW_ONCE_PHOTO_OPENED_LABEL, view_once="opened")
    assert photo_open_mode(opened) == view_once_flow.MODE_OPENED
    plain = Message(sender="Ann", text="hello", id="m1")
    assert photo_open_mode(plain) == ""
    unsent = Message(sender="Ann", text=VIEW_ONCE_PHOTO_LABEL, id="m1", unsent=True)
    assert photo_open_mode(unsent) == ""


# ----------------------------------------------------------------------
# The demo backend enforces once/twice
# ----------------------------------------------------------------------


async def test_demo_backend_opens_a_view_once_photo_once() -> None:
    from m_tui.demo import DemoBackend

    backend = DemoBackend()
    await backend.start()
    try:
        messages = await backend.messages("viewonce")
        target = next(m for m in messages if m.text == VIEW_ONCE_PHOTO_LABEL)
        result = await backend.open_view_once("viewonce", target.id)
        assert result.mime == "image/png"
        assert result.image
        assert result.replays_left == 0
        after = await backend.messages("viewonce")
        opened = next(m for m in after if m.id == target.id)
        assert opened.text == VIEW_ONCE_PHOTO_OPENED_LABEL
        assert opened.view_once == "opened"
        with pytest.raises(BackendError, match="Already opened"):
            await backend.open_view_once("viewonce", target.id)
    finally:
        await backend.close()


async def test_demo_backend_allows_two_replay_openings() -> None:
    from m_tui.demo import DemoBackend

    backend = DemoBackend()
    await backend.start()
    try:
        messages = await backend.messages("viewonce")
        target = next(m for m in messages if m.text == REPLAY_PHOTO_LABEL)
        first = await backend.open_view_once("viewonce", target.id)
        assert first.replays_left == 1
        still_open = next(
            m for m in await backend.messages("viewonce") if m.id == target.id
        )
        assert still_open.text == REPLAY_PHOTO_LABEL
        assert still_open.view_once == "available"
        second = await backend.open_view_once("viewonce", target.id)
        assert second.replays_left == 0
        closed = next(
            m for m in await backend.messages("viewonce") if m.id == target.id
        )
        assert closed.text == REPLAY_PHOTO_OPENED_LABEL
        assert closed.view_once == "opened"
        with pytest.raises(BackendError, match="Already opened"):
            await backend.open_view_once("viewonce", target.id)
    finally:
        await backend.close()
