"""Headless pilot tests for the emoji and transfer modal screens."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from rich.text import Text
from textual.app import App
from textual.screen import ModalScreen
from textual.widgets import DataTable, Input, Static

from m_tui.actions import MAX_UPLOAD_BYTES, EmojiPicker, TransferDialog


class ActionApp(App[None]):
    def __init__(self, modal: ModalScreen[str | None]) -> None:
        super().__init__()
        self.modal = modal
        self.result: str | None = None
        self.result_received = False

    def on_mount(self) -> None:
        self.push_screen(self.modal, self._record_result)

    def _record_result(self, result: str | None) -> None:
        self.result = result
        self.result_received = True


@asynccontextmanager
async def running_screen(modal: ModalScreen[str | None]):
    app = ActionApp(modal)
    async with app.run_test(size=(60, 18)) as pilot:
        await pilot.pause()
        yield app, pilot


def static_text(app: ActionApp, selector: str) -> str:
    content = app.screen.query_one(selector, Static).content
    return content.plain if isinstance(content, Text) else str(content)


async def set_path(app: ActionApp, pilot, value: str) -> None:
    app.screen.query_one("#path", Input).value = value
    await pilot.pause()


async def test_emoji_grid_supports_arrow_navigation_and_enter():
    async with running_screen(EmojiPicker()) as (app, pilot):
        grid = app.screen.query_one("#emoji-grid", DataTable)
        assert grid.has_focus

        await pilot.press("right", "down", "enter")
        await pilot.pause()

        assert app.result_received
        assert app.result == "🙃"


async def test_emoji_escape_returns_none():
    async with running_screen(EmojiPicker()) as (app, pilot):
        await pilot.press("escape")
        await pilot.pause()

        assert app.result_received
        assert app.result is None


@pytest.mark.parametrize("kind", ["image", "file"])
async def test_upload_accepts_regular_file_with_spaces(kind, tmp_path: Path):
    path = tmp_path / "a file with spaces.txt"
    path.write_text("attachment", encoding="utf-8")
    title = "[bold]Alice[/bold]"

    async with running_screen(TransferDialog(kind, title)) as (app, pilot):
        assert static_text(app, "#transfer-recipient") == f"Recipient: {title}"
        assert static_text(app, "#transfer-title") == (
            "Send image" if kind == "image" else "Send file"
        )
        await set_path(app, pilot, str(path))
        await pilot.press("enter")
        await pilot.pause()

        assert app.result_received
        assert app.result == str(path.resolve())


async def test_upload_expands_tilde(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    path = tmp_path / "tilde file.txt"
    path.write_text("attachment", encoding="utf-8")

    async with running_screen(TransferDialog("file", "Alice")) as (app, pilot):
        await set_path(app, pilot, "~/tilde file.txt")
        await pilot.press("enter")
        await pilot.pause()

        assert app.result_received
        assert app.result == str(path.resolve())


async def test_upload_rejects_directory_without_dismissing(tmp_path: Path):
    async with running_screen(TransferDialog("file", "Alice")) as (app, pilot):
        await set_path(app, pilot, str(tmp_path))
        await pilot.press("enter")
        await pilot.pause()

        assert not app.result_received
        assert "regular file" in static_text(app, "#transfer-error")


async def test_upload_enforces_sixteen_mib_limit(tmp_path: Path):
    at_limit = tmp_path / "at-limit.bin"
    over_limit = tmp_path / "over-limit.bin"
    with at_limit.open("wb") as stream:
        stream.truncate(MAX_UPLOAD_BYTES)
    with over_limit.open("wb") as stream:
        stream.truncate(MAX_UPLOAD_BYTES + 1)

    async with running_screen(TransferDialog("file", "Alice")) as (app, pilot):
        await set_path(app, pilot, str(over_limit))
        await pilot.press("enter")
        await pilot.pause()
        assert not app.result_received
        assert "16 MiB" in static_text(app, "#transfer-error")

    async with running_screen(TransferDialog("file", "Alice")) as (app, pilot):
        await set_path(app, pilot, str(at_limit))
        await pilot.press("enter")
        await pilot.pause()
        assert app.result_received
        assert app.result == str(at_limit.resolve())


async def test_save_returns_new_absolute_destination(tmp_path: Path):
    destination = tmp_path / "new destination.txt"

    async with running_screen(TransferDialog("save", "Alice")) as (app, pilot):
        assert static_text(app, "#transfer-title") == "Save attachment"
        await set_path(app, pilot, str(destination))
        await pilot.press("enter")
        await pilot.pause()

        assert app.result_received
        assert app.result == str(destination.resolve())
        assert not destination.exists()


async def test_save_rejects_existing_destination_and_missing_parent(tmp_path: Path):
    existing = tmp_path / "existing.txt"
    existing.write_text("keep", encoding="utf-8")

    async with running_screen(TransferDialog("save", "Alice")) as (app, pilot):
        await set_path(app, pilot, str(existing))
        await pilot.press("enter")
        await pilot.pause()
        assert not app.result_received
        assert "That name is taken" in static_text(app, "#transfer-error")
        assert app.screen.query_one("#path", Input).value == str(
            tmp_path / "existing (2).txt"
        )

    async with running_screen(TransferDialog("save", "Alice")) as (app, pilot):
        await set_path(app, pilot, str(tmp_path / "missing" / "new.txt"))
        await pilot.press("enter")
        await pilot.pause()
        assert not app.result_received
        assert "directory does not exist" in static_text(app, "#transfer-error")


async def test_transfer_escape_and_invalid_kind(tmp_path: Path):
    async with running_screen(TransferDialog("file", "Alice")) as (app, pilot):
        await set_path(app, pilot, str(tmp_path / "unused.txt"))
        await pilot.press("escape")
        await pilot.pause()

        assert app.result_received
        assert app.result is None

    with pytest.raises(ValueError):
        TransferDialog("invalid", "Alice")
