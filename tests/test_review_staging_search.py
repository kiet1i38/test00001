"""Headless tests for the staging-strip, navigation, search and draft review.

Covers five reported defects:

1. staged chips were clipped off the strip with no summary of how many items
   (and which view-once modes) were staged;
2. navigation (search, inbox focus, going back) silently cleared staged items;
3. Enter always opened the first search match, not the highlighted one;
4. opening another chat dropped the reply target and the composer cursor;
5. a multi-line paste kept only its first line.

Every test drives the demo backend; no real account, network or clipboard is
touched.
"""

from __future__ import annotations

import asyncio
import io
from pathlib import Path

from PIL import Image as PILImage
from rich.text import Text
from textual import events
from textual.widgets import Input, Static

from m_tui.app import ConversationView, MessengerApp
from m_tui.clipboard import MAX_CLIPBOARD_BYTES, ClipboardRunResult
from m_tui.demo import DemoBackend
from m_tui.models import ReplyTo
from m_tui.staging import StagedItemWidget, StagingStrip

AMBER = "#fbbf24"


def _png_bytes(colour: tuple[int, int, int] = (200, 30, 30)) -> bytes:
    img = PILImage.new("RGB", (8, 8), colour)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


PNG_BYTES = _png_bytes()


def make_app(backend: DemoBackend) -> MessengerApp:
    app = MessengerApp(backend, demo=True)
    app.AUTO_REFRESH_SECONDS = 60.0
    return app


async def settle(pilot, count: int = 4) -> None:
    for _ in range(count):
        await pilot.pause()


async def wait_until(pilot, predicate, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause()
            await asyncio.sleep(0.005)


async def open_chat(app: MessengerApp, pilot, thread_id: str) -> None:
    await wait_until(pilot, lambda: len(app._conversation_state.visible_conversations) > 0)
    await app._open_conversation(thread_id)
    await wait_until(pilot, lambda: app._conversation_state.rendered_thread_id == thread_id)
    await settle(pilot)


def static_text(app: MessengerApp, selector: str) -> str:
    content = app.query_one(selector, Static).content
    return content.plain if isinstance(content, Text) else str(content)


def status_text(app: MessengerApp) -> str:
    return static_text(app, "#status")


def shortcuts_text(app: MessengerApp) -> str:
    return static_text(app, "#shortcuts")


def strip(app: MessengerApp) -> StagingStrip:
    return app.query_one("#staging-strip", StagingStrip)


def summary_widget(app: MessengerApp) -> Static:
    return app.query_one("#staged-summary", Static)


def staged_items(app: MessengerApp, thread_id: str | None = None):
    tid = thread_id if thread_id is not None else app._selected_id
    return app._staging.items(tid)


async def stage_files(app: MessengerApp, pilot, paths: list[Path]) -> None:
    """Stage files through a terminal paste of one absolute path per line."""
    composer = app.query_one("#composer", Input)
    composer.focus()
    composer.post_message(events.Paste("\n".join(str(p) for p in paths)))
    await settle(pilot)


# ---------------------------------------------------------------------------
# Clipboard fakes (Ctrl+V never touches the real clipboard)
# ---------------------------------------------------------------------------


def _wl_list_key() -> tuple[str, ...]:
    return ("wl-paste", "--list-types")


def _wl_read_key(mime: str) -> tuple[str, ...]:
    return ("wl-paste", "--no-newline", "--type", mime)


def _text_only_runner(text: str):
    responses = {
        _wl_list_key(): ClipboardRunResult(returncode=0, stdout=b"text/plain\n"),
        _wl_read_key("text/plain"): ClipboardRunResult(
            returncode=0, stdout=text.encode("utf-8")
        ),
    }

    def runner(argv, *, timeout=3.0, max_bytes=MAX_CLIPBOARD_BYTES):
        key = tuple(argv)
        if key in responses:
            return responses[key]
        return ClipboardRunResult(returncode=1, stderr=b"unexpected argv")

    return runner


def _wayland_which(name: str) -> str | None:
    return "/usr/bin/wl-paste" if name == "wl-paste" else None


def make_app_with_clipboard(text: str) -> MessengerApp:
    app = make_app(DemoBackend())
    app._resources._clipboard_runner = _text_only_runner(text)
    app._resources._clipboard_environ = {"WAYLAND_DISPLAY": "wayland-0"}
    app._resources._clipboard_which = _wayland_which
    return app


def _overlaps(region, other) -> bool:
    return not (
        region.right <= other.x
        or region.x >= other.right
        or region.bottom <= other.y
        or region.y >= other.bottom
    )


# ---------------------------------------------------------------------------
# 1. Hidden staged items: summary, newest chip reveal, sideways wheel
# ---------------------------------------------------------------------------


def test_summary_helper_counts_modes_only_in_encrypted_chats():
    from m_tui.staging import staged_summary

    once = type("Item", (), {"view_once": "once"})()
    normal = type("Item", (), {"view_once": ""})()
    items = [once, normal, normal]

    assert staged_summary(items, encrypted=True, budget=40).plain == (
        "3 items: 1 once, 2 normal"
    )
    # Modes stay out of plain chats, which cannot send view-once attachments.
    assert staged_summary(items, encrypted=False, budget=40).plain == "3 items"
    assert staged_summary([normal], encrypted=True, budget=40).plain == "1 item"
    # A tight budget keeps the count instead of overflowing the strip.
    wide = staged_summary([normal] * 10, encrypted=True, budget=12)
    assert wide.plain == "10 items"


async def test_stage_then_view_once_then_stage_more_shows_mixed_summary(
    tmp_path: Path,
) -> None:
    """80x24: 3 staged items, 1 once + 2 normal, all visible in the summary."""
    app = make_app(DemoBackend())
    photo = tmp_path / "first_photo.png"
    photo.write_bytes(PNG_BYTES)
    second = tmp_path / "second_photo.png"
    second.write_bytes(_png_bytes((10, 200, 10)))
    third = tmp_path / "notes.txt"
    third.write_text("document body", encoding="utf-8")

    async with app.run_test(size=(80, 24)) as pilot:
        await open_chat(app, pilot, "design")

        await stage_files(app, pilot, [photo])
        await wait_until(pilot, lambda: len(staged_items(app)) == 1)
        await pilot.press("f6")
        await settle(pilot)
        assert staged_items(app)[0].view_once == "once"

        await stage_files(app, pilot, [second, third])
        await settle(pilot)
        items = staged_items(app)
        assert len(items) == 3
        # Newly staged photos start as normal, never inheriting the mode.
        assert [item.view_once for item in items] == ["once", "", ""]

        summary = summary_widget(app)
        assert summary.content.plain == "3 items\n1 once\n2 normal"
        # The mode part uses the same amber as the active view-once label.
        styles = " ".join(str(span.style) for span in summary.content.spans)
        assert AMBER in styles, styles

        strip_widget = strip(app)
        assert strip_widget.has_class("visible")
        summary_region = summary.region
        assert summary_region.width > 0 and summary_region.height > 0
        assert summary_region.x >= strip_widget.region.x
        assert summary_region.right <= strip_widget.region.right

        # The newest chip is scrolled into the visible part of the strip.
        chips = list(strip_widget.query(StagedItemWidget))
        assert len(chips) == 3
        assert _overlaps(chips[-1].region, strip_widget.region)

        # Enter sends all three; only the one marked once goes view-once.
        before = list(await app.backend.messages("design"))
        attachments_before = sum(1 for m in before if m.attachment_id)
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: not app._staging.has_items("design") and not app._composer_state.transferring,
        )
        await settle(pilot)
        messages = await app.backend.messages("design")
        sent = sum(1 for m in messages if m.attachment_id)
        assert sent - attachments_before == 2
        assert len(messages) - len(before) == 3
        assert app.backend.view_once_sent == [("design", "once", "photo")]


async def test_summary_in_plain_chat_never_mentions_modes(tmp_path: Path) -> None:
    app = make_app(DemoBackend())
    first = tmp_path / "a.png"
    first.write_bytes(PNG_BYTES)
    second = tmp_path / "b.txt"
    second.write_text("hello", encoding="utf-8")

    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(app, pilot, "alice")
        await stage_files(app, pilot, [first, second])
        await settle(pilot)
        assert summary_widget(app).content.plain == "2 items"


async def test_summary_and_newest_chip_fit_a_narrow_window(tmp_path: Path) -> None:
    """60x20 narrow layout: the summary still fits and a chip stays visible."""
    app = make_app(DemoBackend())
    files = []
    for index in range(2):
        path = tmp_path / f"narrow_{index}.png"
        path.write_bytes(PNG_BYTES)
        files.append(path)

    async with app.run_test(size=(60, 20)) as pilot:
        await open_chat(app, pilot, "design")
        await stage_files(app, pilot, files)
        await settle(pilot)

        strip_widget = strip(app)
        summary = summary_widget(app)
        assert summary.content.plain == "2 items"
        assert summary.region.width >= len("2 items")
        assert summary.region.right <= strip_widget.region.right

        chips = list(strip_widget.query(StagedItemWidget))
        assert len(chips) == 2
        assert _overlaps(chips[-1].region, strip_widget.region)


async def test_wheel_over_the_strip_scrolls_it_sideways(tmp_path: Path) -> None:
    app = make_app(DemoBackend())
    files = []
    for index in range(3):
        path = tmp_path / f"wheel_{index}.png"
        path.write_bytes(PNG_BYTES)
        files.append(path)

    async with app.run_test(size=(80, 24)) as pilot:
        await open_chat(app, pilot, "design")
        await stage_files(app, pilot, files)
        await settle(pilot)

        strip_widget = strip(app)
        await wait_until(pilot, lambda: strip_widget.max_scroll_x > 0)
        strip_widget.scroll_to(x=0, animate=False, immediate=True)
        await settle(pilot)
        assert strip_widget.scroll_offset.x == 0

        strip_widget.post_message(
            events.MouseScrollDown(strip_widget, 1, 1, 0, 3, 0, False, False, False)
        )
        await wait_until(pilot, lambda: strip_widget.scroll_offset.x > 0)
        scrolled = strip_widget.scroll_offset.x

        strip_widget.post_message(
            events.MouseScrollUp(strip_widget, 1, 1, 0, -3, 0, False, False, False)
        )
        await wait_until(pilot, lambda: strip_widget.scroll_offset.x < scrolled)


# ---------------------------------------------------------------------------
# 2. Navigation must never clear staged items
# ---------------------------------------------------------------------------


async def test_search_and_back_keep_staged_items(tmp_path: Path) -> None:
    app = make_app(DemoBackend())
    files = []
    for index in range(2):
        path = tmp_path / f"keep_{index}.png"
        path.write_bytes(PNG_BYTES)
        files.append(path)

    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(app, pilot, "alice")
        await stage_files(app, pilot, files)
        assert len(staged_items(app)) == 2

        # Reading the chat (conversation focused) is where "/" reaches search.
        app.query_one("#conversation", ConversationView).focus()
        await settle(pilot)
        await pilot.press("/")
        await wait_until(pilot, lambda: app.focused is app.query_one("#search", Input))
        await settle(pilot)
        assert len(staged_items(app, "alice")) == 2

        await pilot.press("escape")
        await settle(pilot)
        assert len(staged_items(app, "alice")) == 2

        # Reopening the chat still shows the staged items.
        await open_chat(app, pilot, "alice")
        assert len(staged_items(app)) == 2
        assert strip(app).has_class("visible")


async def test_tab_then_escape_from_the_inbox_keeps_staged_items(
    tmp_path: Path,
) -> None:
    app = make_app(DemoBackend())
    path = tmp_path / "tab.png"
    path.write_bytes(PNG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(app, pilot, "alice")
        await stage_files(app, pilot, [path])
        assert len(staged_items(app)) == 1

        app.query_one("#inbox").focus()
        await settle(pilot)
        await pilot.press("escape")
        await settle(pilot)
        assert len(staged_items(app, "alice")) == 1


async def test_only_escape_with_the_composer_focused_clears_staged_items(
    tmp_path: Path,
) -> None:
    app = make_app(DemoBackend())
    path = tmp_path / "esc.png"
    path.write_bytes(PNG_BYTES)

    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(app, pilot, "alice")
        await stage_files(app, pilot, [path])
        assert "Esc clear" in shortcuts_text(app)

        app.query_one("#conversation", ConversationView).focus()
        await settle(pilot)
        await pilot.press("escape")
        await settle(pilot)
        assert len(staged_items(app, "alice")) == 1, "navigation must not clear"

        await open_chat(app, pilot, "alice")
        app.query_one("#composer", Input).focus()
        await settle(pilot)
        await pilot.press("escape")
        await settle(pilot)
        assert len(staged_items(app, "alice")) == 0


async def test_narrow_search_is_visible_and_returns_to_the_chat(
    tmp_path: Path,
) -> None:
    """60x20: '/' shows the search field, keeps staging, Esc returns to the chat."""
    app = make_app(DemoBackend())
    path = tmp_path / "narrow.png"
    path.write_bytes(PNG_BYTES)

    async with app.run_test(size=(60, 20)) as pilot:
        await open_chat(app, pilot, "design")
        await stage_files(app, pilot, [path])
        composer = app.query_one("#composer", Input)
        composer.value = "draft stays"
        app.query_one("#conversation", ConversationView).focus()
        await settle(pilot)

        await pilot.press("/")
        await wait_until(pilot, lambda: app.focused is app.query_one("#search", Input))
        await settle(pilot)

        # The chat is still open and nothing staged was dropped.
        assert app._selected_id == "design"
        assert len(staged_items(app)) == 1
        search = app.query_one("#search", Input)
        assert search.region.width > 0
        assert search.styles.display != "none"

        await pilot.press("d", "e", "s")
        await settle(pilot)
        assert search.value == "des"
        assert composer.value == "draft stays", "typing must not hit the composer"

        await pilot.press("escape")
        await settle(pilot)
        assert app.focused is composer
        assert app._selected_id == "design"
        assert len(staged_items(app)) == 1
        assert composer.value == "draft stays"


# ---------------------------------------------------------------------------
# 3. Search highlight
# ---------------------------------------------------------------------------


async def test_enter_opens_the_highlighted_match() -> None:
    app = make_app(DemoBackend())

    async with app.run_test(size=(110, 32)) as pilot:
        await wait_until(pilot, lambda: len(app._conversation_state.visible_conversations) > 0)
        await pilot.press("/")
        await wait_until(pilot, lambda: app.focused is app.query_one("#search", Input))
        await pilot.press("a")
        await settle(pilot)
        assert len(app._conversation_state.visible_conversations) > 1

        await pilot.press("down")
        await settle(pilot)
        highlighted = app._conversation_state.highlighted_id
        assert highlighted is not None
        assert highlighted != str(app._conversation_state.visible_conversations[0].id)

        await pilot.press("enter")
        await wait_until(pilot, lambda: app._selected_id is not None)
        await settle(pilot)
        assert app._selected_id == highlighted


async def test_up_and_down_move_the_search_highlight() -> None:
    app = make_app(DemoBackend())

    async with app.run_test(size=(110, 32)) as pilot:
        await wait_until(pilot, lambda: len(app._conversation_state.visible_conversations) > 0)
        await pilot.press("/")
        await wait_until(pilot, lambda: app.focused is app.query_one("#search", Input))
        await pilot.press("a")
        await settle(pilot)
        inbox = app.query_one("#inbox")
        assert inbox.index == 0

        first = app._conversation_state.highlighted_id
        await pilot.press("down")
        await settle(pilot)
        assert inbox.index == 1
        assert app._conversation_state.highlighted_id != first
        second = app._conversation_state.highlighted_id

        await pilot.press("up")
        await settle(pilot)
        assert inbox.index == 0
        assert app._conversation_state.highlighted_id == first
        assert second != first

        # Up at the top stays put instead of wrapping.
        await pilot.press("up")
        await settle(pilot)
        assert inbox.index == 0


async def test_typing_resets_the_highlight_to_the_first_match() -> None:
    app = make_app(DemoBackend())

    async with app.run_test(size=(110, 32)) as pilot:
        await wait_until(pilot, lambda: len(app._conversation_state.visible_conversations) > 0)
        await pilot.press("/")
        await wait_until(pilot, lambda: app.focused is app.query_one("#search", Input))
        await pilot.press("a")
        await settle(pilot)
        await pilot.press("down")
        await settle(pilot)
        assert app.query_one("#inbox").index == 1

        await pilot.press("l")
        await settle(pilot)
        assert app.query_one("#inbox").index == 0
        assert app._conversation_state.highlighted_id == str(app._conversation_state.visible_conversations[0].id)


async def test_background_refresh_keeps_the_highlighted_chat() -> None:
    app = make_app(DemoBackend())
    backend = app.backend

    async with app.run_test(size=(110, 32)) as pilot:
        await wait_until(pilot, lambda: len(app._conversation_state.visible_conversations) > 0)
        await pilot.press("/")
        await wait_until(pilot, lambda: app.focused is app.query_one("#search", Input))
        await pilot.press("a")
        await settle(pilot)
        await pilot.press("down")
        await settle(pilot)
        highlighted = app._conversation_state.highlighted_id
        assert highlighted is not None
        assert highlighted != str(app._conversation_state.visible_conversations[0].id)

        # A new message reorders the inbox under a running refresh.
        await backend.send("alice", "a fresh message bumps alice to the top")
        await app._controllers.refresh._refresh_conversations()
        await settle(pilot)

        assert app._conversation_state.highlighted_id == highlighted
        inbox = app.query_one("#inbox")
        item = inbox.children[inbox.index]
        assert item.conversation_id == highlighted
        assert app._conversation_state.visible_conversations[0].id == "alice"


# ---------------------------------------------------------------------------
# 4. Drafts: reply target and cursor position per chat
# ---------------------------------------------------------------------------


async def test_reply_target_and_cursor_survive_a_chat_switch() -> None:
    app = make_app(DemoBackend())

    async with app.run_test(size=(100, 32)) as pilot:
        await open_chat(app, pilot, "alice")
        composer = app.query_one("#composer", Input)
        composer.value = "draft text for alice"
        await settle(pilot)
        composer.cursor_position = 4
        await settle(pilot)

        await pilot.press("up", "r")
        await wait_until(pilot, lambda: app._composer_state.reply_target is not None)
        target = app._composer_state.reply_target
        assert target is not None

        await open_chat(app, pilot, "bob")
        assert app._composer_state.reply_target is None
        assert composer.value == ""

        await open_chat(app, pilot, "alice")
        assert app._composer_state.reply_target is not None
        assert app._composer_state.reply_target[1] == target[1]
        assert composer.value == "draft text for alice"
        assert composer.cursor_position == 4


async def test_unsent_message_drops_the_saved_reply_target() -> None:
    app = make_app(DemoBackend())

    async with app.run_test(size=(100, 32)) as pilot:
        await open_chat(app, pilot, "alice")
        own = next(m for m in app._current_messages if m.from_me)
        app._composer_state.reply_target = (
            "alice",
            own.id,
            ReplyTo(sender=str(own.sender), text=str(own.text), id=own.id),
        )
        app._composer_state.reply_drafts["alice"] = app._composer_state.reply_target

        await app._controllers.message_actions._perform_message_action("alice", own.id, "unsend")
        await settle(pilot)
        assert app._composer_state.reply_target is None
        assert "alice" not in app._composer_state.reply_drafts


async def test_attachment_send_keeps_an_armed_reply_and_says_so(
    tmp_path: Path,
) -> None:
    app = make_app(DemoBackend())
    path = tmp_path / "attachment.png"
    path.write_bytes(PNG_BYTES)

    async with app.run_test(size=(100, 32)) as pilot:
        await open_chat(app, pilot, "alice")
        await pilot.press("up", "r")
        await wait_until(pilot, lambda: app._composer_state.reply_target is not None)
        target = app._composer_state.reply_target

        await stage_files(app, pilot, [path])
        await settle(pilot)
        await pilot.press("enter")
        await wait_until(
            pilot, lambda: not app._staging.has_items("alice") and not app._composer_state.transferring
        )
        await settle(pilot)

        assert app._composer_state.reply_target is not None, "reply must stay armed"
        assert app._composer_state.reply_target[1] == target[1]
        assert "Attachment sent; the reply still waits for text." in status_text(app)


# ---------------------------------------------------------------------------
# 5. Multi-line paste is joined into one message
# ---------------------------------------------------------------------------


async def test_terminal_paste_joins_lines() -> None:
    app = make_app(DemoBackend())

    async with app.run_test(size=(100, 32)) as pilot:
        await open_chat(app, pilot, "alice")
        composer = app.query_one("#composer", Input)
        composer.focus()
        await settle(pilot)

        composer.post_message(events.Paste("first line\n  second line  \n\nthird"))
        await wait_until(pilot, lambda: composer.value != "")
        await settle(pilot)

        assert composer.value == "first line second line third"
        assert "Joined 3 lines into one message." in status_text(app)


async def test_ctrl_v_clipboard_text_joins_lines() -> None:
    app = make_app_with_clipboard("one\ntwo\nthree")

    async with app.run_test(size=(100, 32)) as pilot:
        await open_chat(app, pilot, "alice")
        composer = app.query_one("#composer", Input)
        composer.focus()
        await settle(pilot)

        await pilot.press("ctrl+v")
        await wait_until(pilot, lambda: composer.value != "")
        await settle(pilot)

        assert composer.value == "one two three"
        assert "Joined 3 lines into one message." in status_text(app)


async def test_single_line_paste_keeps_the_old_behavior() -> None:
    app = make_app(DemoBackend())

    async with app.run_test(size=(100, 32)) as pilot:
        await open_chat(app, pilot, "alice")
        composer = app.query_one("#composer", Input)
        composer.focus()
        await settle(pilot)

        composer.post_message(events.Paste("just one line"))
        await wait_until(pilot, lambda: composer.value != "")
        await settle(pilot)

        assert composer.value == "just one line"
        assert "Joined" not in status_text(app)


async def test_file_path_paste_still_stages_instead_of_typing(
    tmp_path: Path,
) -> None:
    app = make_app(DemoBackend())
    first = tmp_path / "one.png"
    first.write_bytes(PNG_BYTES)
    second = tmp_path / "two.txt"
    second.write_text("body", encoding="utf-8")

    async with app.run_test(size=(100, 32)) as pilot:
        await open_chat(app, pilot, "alice")
        composer = app.query_one("#composer", Input)
        composer.focus()
        await settle(pilot)

        composer.post_message(events.Paste(f"{first}\n{second}"))
        await wait_until(pilot, lambda: len(staged_items(app)) == 2)
        await settle(pilot)

        assert composer.value == ""
        assert "Joined" not in status_text(app)


async def test_strip_follows_the_new_height_on_the_same_resize(tmp_path: Path) -> None:
    app = make_app(DemoBackend())
    photo = tmp_path / "photo.png"
    photo.write_bytes(PNG_BYTES)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_chat(app, pilot, "design")
        await stage_files(app, pilot, [photo])
        await settle(pilot)
        assert not strip(app).has_class("compact")
        await pilot.resize_terminal(60, 16)
        await settle(pilot)
        assert strip(app).has_class("compact")
        await pilot.resize_terminal(80, 24)
        await settle(pilot)
        assert not strip(app).has_class("compact")
