"""Headless end-to-end tests for messenger emoji and attachment actions."""

from __future__ import annotations

import asyncio
from pathlib import Path

from rich.text import Text
from textual.widgets import Input, Static

from m_tui.actions import EmojiPicker, TransferDialog
from m_tui.app import (
    AttachmentItem,
    AttachmentPicker,
    ConversationView,
    MessageWidget,
    MessengerApp,
)
from m_tui.demo import DemoBackend
from m_tui.models import Conversation

JPEG_BYTES = (
    b"\xFF\xD8\xFF\xE0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    b"\xFF\xD9"
)


class CountingDemoBackend(DemoBackend):
    def __init__(self) -> None:
        super().__init__()
        self.conversation_calls = 0
        self.message_calls = 0

    async def conversations(self) -> list[Conversation]:
        self.conversation_calls += 1
        return await super().conversations()

    async def messages(self, thread_id: str):
        self.message_calls += 1
        return await super().messages(thread_id)


class BlockingDemoBackend(DemoBackend):
    def __init__(self) -> None:
        super().__init__()
        self.attachment_calls = 0
        self.send_started = asyncio.Event()
        self.send_release = asyncio.Event()

    async def send_attachment(self, thread_id: str, path: str, *, image: bool) -> None:
        self.attachment_calls += 1
        self.send_started.set()
        await self.send_release.wait()
        await super().send_attachment(thread_id, path, image=image)


class FailingDemoBackend(DemoBackend):
    async def send_attachment(self, thread_id: str, path: str, *, image: bool) -> None:
        raise RuntimeError("attachment store offline")


def make_app(
    backend: DemoBackend,
    *,
    refresh: float = 60.0,
    demo: bool = True,
) -> MessengerApp:
    app = MessengerApp(backend, demo=demo)
    app.AUTO_REFRESH_SECONDS = refresh
    return app


async def settle(pilot, count: int = 4) -> None:
    for _ in range(count):
        await pilot.pause()


async def wait_until(pilot, predicate, timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause()
            await asyncio.sleep(0.005)


def static_text(app: MessengerApp, selector: str) -> str:
    content = app.query_one(selector, Static).content
    return content.plain if isinstance(content, Text) else str(content)


def log_text(app: MessengerApp) -> str:
    view = app.query_one("#conversation", ConversationView)
    lines: list[str] = []
    for child in view.children:
        if isinstance(child, MessageWidget):
            for sub in child.children:
                if isinstance(sub, Static):
                    content = sub.content
                    lines.append(content.plain if isinstance(content, Text) else str(content))
        elif isinstance(child, Static):
            content = child.content
            lines.append(content.plain if isinstance(content, Text) else str(content))
    return "\n".join(lines)


async def open_alice(app: MessengerApp, pilot) -> None:
    await pilot.press("enter")
    await wait_until(pilot, lambda: app._conversation_state.rendered_thread_id == "alice")
    await settle(pilot)


async def set_transfer_path(app: MessengerApp, pilot, path: Path) -> None:
    dialog = app.screen
    assert isinstance(dialog, TransferDialog)
    dialog.query_one("#path", Input).value = str(path)
    await pilot.pause()
    await pilot.press("enter")


async def test_emoji_inserts_at_cursor_and_sends_draft() -> None:
    backend = DemoBackend()
    app = make_app(backend)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.value = "hello world"
        composer.cursor_position = 5
        await settle(pilot)

        await pilot.press("f2")
        await wait_until(pilot, lambda: isinstance(app.screen, EmojiPicker))
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: not isinstance(app.screen, EmojiPicker)
            and composer.value == "hello😀 world",
        )
        await settle(pilot)

        assert app._composer_state.drafts["alice"] == "hello😀 world"
        assert composer.has_focus
        await pilot.press("enter")
        await wait_until(pilot, lambda: not app._composer_state.sending and not composer.value)

        messages = await backend.messages("alice")
        assert messages[-1].sender == "You"
        assert messages[-1].text == "hello😀 world"
        assert "Message sent" in static_text(app, "#status")


async def test_modal_cancellation_preserves_draft_and_actions_require_thread() -> None:
    backend = DemoBackend()
    app = make_app(backend)

    async with app.run_test(size=(80, 26)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.value = "unsent draft"
        await settle(pilot)

        await pilot.press("f2")
        await wait_until(pilot, lambda: isinstance(app.screen, EmojiPicker))
        await pilot.press("escape")
        await wait_until(pilot, lambda: app._lifecycle.modal_depth == 0)
        await settle(pilot)
        assert composer.value == "unsent draft"
        assert app._composer_state.drafts["alice"] == "unsent draft"
        assert "cancelled" in static_text(app, "#status")

        await pilot.press("f3")
        await wait_until(pilot, lambda: isinstance(app.screen, TransferDialog))
        await pilot.press("escape")
        await wait_until(pilot, lambda: app._lifecycle.modal_depth == 0)
        await settle(pilot)
        assert composer.value == "unsent draft"
        assert not any(
            message.attachment_id for message in await backend.messages("alice")
        )

        app.action_back()
        await settle(pilot)
        await pilot.press("f2")
        await settle(pilot)
        assert not isinstance(app.screen, EmojiPicker)
        assert "Open a conversation" in static_text(app, "#status")


async def test_image_send_and_save_roundtrip_preserves_draft(tmp_path: Path) -> None:
    backend = DemoBackend()
    app = make_app(backend)
    source = tmp_path / "photo image.jpg"
    destination = tmp_path / "saved image.jpg"
    source.write_bytes(JPEG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.value = "image draft"
        await settle(pilot)

        await pilot.press("f3")
        await wait_until(pilot, lambda: isinstance(app.screen, TransferDialog))
        await set_transfer_path(app, pilot, source)
        await wait_until(
            pilot,
            lambda: not app._composer_state.transferring
            and app._lifecycle.modal_depth == 0
            and any(message.attachment_id for message in app._current_messages),
        )
        await settle(pilot)

        messages = await backend.messages("alice")
        attachment = messages[-1]
        assert attachment.attachment_id
        assert "photo image.jpg" in attachment.text
        assert composer.value == "image draft"
        assert app._composer_state.drafts["alice"] == "image draft"
        assert "Image sent" in static_text(app, "#status")

        await pilot.press("f5")
        await wait_until(pilot, lambda: isinstance(app.screen, TransferDialog))
        assert not isinstance(app.screen, AttachmentPicker)
        assert app.screen.kind == "save"
        await set_transfer_path(app, pilot, destination)
        await wait_until(
            pilot,
            lambda: destination.exists() and not app._composer_state.transferring,
        )
        await settle(pilot)

        assert destination.read_bytes() == JPEG_BYTES
        assert composer.value == "image draft"
        assert "Attachment saved" in static_text(app, "#status")


async def test_document_roundtrip_uses_keyboard_attachment_choice(
    tmp_path: Path,
) -> None:
    backend = DemoBackend()
    app = make_app(backend)
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    destination = tmp_path / "chosen.txt"
    first.write_bytes(b"first document")
    second.write_bytes(b"second document\x00with binary data")

    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.value = "document draft"
        await settle(pilot)

        for path, count in ((first, 1), (second, 2)):
            await pilot.press("f4")
            await wait_until(pilot, lambda: isinstance(app.screen, TransferDialog))
            await set_transfer_path(app, pilot, path)
            await wait_until(
                pilot,
                lambda count=count: not app._composer_state.transferring
                and app._lifecycle.modal_depth == 0
                and len(
                    [m for m in app._current_messages if m.attachment_id]
                )
                == count,
            )
            await settle(pilot)

        await pilot.press("f5")
        await wait_until(pilot, lambda: isinstance(app.screen, AttachmentPicker))
        assert len(app.screen.query(AttachmentItem)) == 2
        await pilot.press("down", "enter")
        await wait_until(pilot, lambda: isinstance(app.screen, TransferDialog))
        assert app.screen.kind == "save"
        await set_transfer_path(app, pilot, destination)
        await wait_until(
            pilot,
            lambda: destination.exists() and not app._composer_state.transferring,
        )

        assert destination.read_bytes() == second.read_bytes()
        assert composer.value == "document draft"
        assert app._composer_state.drafts["alice"] == "document draft"


async def test_auto_refresh_skips_unchanged_dom_and_pauses_for_modal() -> None:
    backend = CountingDemoBackend()
    app = make_app(backend, refresh=0.03)

    async with app.run_test(size=(90, 26)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.value = "refresh draft"
        composer.focus()
        await settle(pilot)
        inbox_items = list(app.query("ConversationItem"))
        rendered_messages = app._current_messages
        widget_ids = set(app._resources._message_widgets.keys())

        await wait_until(pilot, lambda: backend.conversation_calls >= 2)
        await wait_until(pilot, lambda: backend.message_calls >= 2)
        await settle(pilot)
        assert list(app.query("ConversationItem")) == inbox_items
        assert app._current_messages is rendered_messages
        # Unchanged refresh does not remount widgets.
        assert set(app._resources._message_widgets.keys()) == widget_ids
        assert composer.value == "refresh draft"
        assert composer.has_focus

        await pilot.press("f2")
        await wait_until(pilot, lambda: isinstance(app.screen, EmojiPicker))
        calls_while_open = backend.conversation_calls
        await asyncio.sleep(0.12)
        await pilot.pause()
        assert backend.conversation_calls == calls_while_open

        await pilot.press("escape")
        await wait_until(pilot, lambda: app._lifecycle.modal_depth == 0)
        await wait_until(
            pilot,
            lambda: backend.conversation_calls > calls_while_open,
        )
        assert composer.value == "refresh draft"


async def test_duplicate_transfer_is_rejected_while_send_is_blocked(
    tmp_path: Path,
) -> None:
    backend = BlockingDemoBackend()
    app = make_app(backend)
    source = tmp_path / "blocked.jpg"
    source.write_bytes(JPEG_BYTES)

    async with app.run_test(size=(90, 26)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.value = "safe draft"
        await settle(pilot)
        await pilot.press("f3")
        await wait_until(pilot, lambda: isinstance(app.screen, TransferDialog))
        dialog = app.screen
        assert isinstance(dialog, TransferDialog)
        dialog.query_one("#path", Input).value = str(source)
        await pilot.pause()
        confirm_task = asyncio.create_task(pilot.press("enter"))
        await asyncio.wait_for(backend.send_started.wait(), timeout=1)

        await app.action_send_image()
        await app._controllers.send._send_current()
        assert backend.attachment_calls == 1
        assert app._lifecycle.modal_depth == 0
        assert composer.value == "safe draft"

        backend.send_release.set()
        await asyncio.wait_for(confirm_task, timeout=2)
        await wait_until(
            pilot,
            lambda: not app._composer_state.transferring
            and any(message.attachment_id for message in app._current_messages),
        )
        assert backend.attachment_calls == 1
        assert composer.value == "safe draft"


async def test_stale_transfer_waiting_for_backend_lock_is_not_sent(
    tmp_path: Path,
) -> None:
    backend = BlockingDemoBackend()
    app = make_app(backend)
    source = tmp_path / "stale.txt"
    source.write_text("do not send", encoding="utf-8")

    async with app.run_test(size=(90, 26)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.value = "stale draft"
        await settle(pilot)

        async with app._backend_lock:
            task = asyncio.create_task(
                app._controllers.send._send_attachment("alice", str(source), image=False)
            )
            await asyncio.sleep(0)
            assert app._composer_state.transferring
            app.action_back()
            assert app._selected_id is None
        await asyncio.wait_for(task, timeout=1)
        await settle(pilot)

        assert backend.attachment_calls == 0
        assert not app._composer_state.transferring
        assert app._composer_state.drafts["alice"] == "stale draft"


async def test_attachment_error_is_visible_and_preserves_draft(
    tmp_path: Path,
) -> None:
    backend = FailingDemoBackend()
    app = make_app(backend)
    source = tmp_path / "document.txt"
    source.write_text("document", encoding="utf-8")

    async with app.run_test(size=(90, 26)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.value = "error draft"
        await settle(pilot)
        await pilot.press("f4")
        await wait_until(pilot, lambda: isinstance(app.screen, TransferDialog))
        await set_transfer_path(app, pilot, source)
        await wait_until(
            pilot,
            lambda: "File send failed" in static_text(app, "#status"),
        )
        await settle(pilot)

        assert "attachment store offline" in static_text(app, "#status")
        assert "Draft kept" in static_text(app, "#status")
        assert composer.value == "error draft"
        assert not composer.disabled


async def test_changed_auto_refresh_preserves_scroll_and_composer_focus() -> None:
    backend = CountingDemoBackend()
    await backend.start()
    for index in range(40):
        await backend.send("alice", f"seeded message {index}")
    app = make_app(backend, refresh=0.03)

    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot)
        await open_alice(app, pilot)
        composer = app.query_one("#composer", Input)
        composer.focus()
        view = app.query_one("#conversation", ConversationView)
        view.scroll_to(y=0, animate=False)
        await settle(pilot)
        assert view.scroll_y == 0
        message_count = len(app._current_messages)

        await backend.send("alice", "new live message")
        await wait_until(
            pilot,
            lambda: len(app._current_messages) == message_count + 1,
        )
        await settle(pilot)

        assert view.scroll_y == 0
        assert composer.has_focus


# -- Restored narrow layout tests (review fix 1) ---------------------------


async def test_narrow_layout_switches_between_inbox_and_chat() -> None:
    """Fix 1: narrow layout restored (without header assertions)."""
    backend = DemoBackend()
    app = make_app(backend)

    async with app.run_test(size=(48, 24)) as pilot:
        await settle(pilot)
        inbox_pane = app.query_one("#inbox-pane")
        chat_pane = app.query_one("#chat-pane")
        assert app.screen.has_class("narrow")
        assert not app.screen.has_class("chat-open")
        assert chat_pane.styles.display == "none"

        await pilot.press("enter")
        await settle(pilot)
        assert app.screen.has_class("chat-open")
        assert inbox_pane.styles.display == "none"
        assert chat_pane.styles.display == "block"

        await pilot.press("escape")
        await settle(pilot)
        assert not app.screen.has_class("chat-open")
        assert inbox_pane.styles.display != "none"
        assert chat_pane.styles.display == "none"


async def test_narrow_shortcuts_and_search_shows_the_inbox_pane() -> None:
    """Fix 1: narrow shortcuts text and action_search behavior."""
    backend = DemoBackend()
    app = make_app(backend)

    async with app.run_test(size=(48, 24)) as pilot:
        await settle(pilot)
        # Narrow with no chat open.
        hints = static_text(app, "#shortcuts")
        assert "Enter open" in hints

        await open_alice(app, pilot)
        # Narrow with chat open.
        hints = static_text(app, "#shortcuts")
        assert "Esc inbox" in hints

        # action_search in narrow mode shows the search over the open chat
        # and keeps that chat selected, so Esc can return to it.
        app.action_search()
        await settle(pilot)
        assert app._selected_id == "alice"
        assert app.screen.has_class("searching")
        assert app.focused is app.query_one("#search", Input)
        assert app.query_one("#search", Input).styles.display != "none"

        app.action_back()
        await settle(pilot)
        assert not app.screen.has_class("searching")
        assert app._selected_id == "alice"
        assert app.focused is app.query_one("#composer", Input)
