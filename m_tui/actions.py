"""Modal emoji and attachment actions for the messenger interface."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Input, Static

from .models import Message

MAX_UPLOAD_BYTES = 16 * 1024 * 1024
_EMOJI_COLUMNS = 10
_EMOJIS = (
    "😀", "😃", "😄", "😁", "😆", "😅", "😂", "🤣", "😊", "😇",
    "🙂", "🙃", "😉", "😌", "😍", "🥰", "😘", "😗", "😙", "😚",
    "😋", "😛", "😝", "😜", "🤪", "🤨", "🧐", "🤓", "😎", "🤩",
    "🥳", "😏", "😒", "😞", "😔", "😟", "😕", "🙁", "☹️", "😣",
    "😖", "😫", "😩", "🥺", "😢", "😭", "😤", "😠", "😡", "🤬",
    "🤯", "😳", "🥵", "🥶", "😱", "😨", "😰", "😥", "😓", "🤗",
    "🤔", "🤭", "🤫", "🤥", "😶", "😐", "😑", "😬", "🙄", "😯",
    "😦", "😧", "😮", "😲", "🥱", "😴", "🤤", "😪", "😵", "🤐",
    "🥴", "🤢", "🤮", "🤧", "😷", "🤒", "🤕", "🤑", "🤠", "😈",
    "👿", "👻", "💀", "👽", "🤖", "💩", "🔥", "✨", "🎉", "❤️",
)


class EmojiPicker(ModalScreen[str | None]):
    """A keyboard-browsable grid which returns the selected emoji."""

    CSS = """
    EmojiPicker {
        align: center middle;
        background: #071418 80%;
    }

    EmojiPicker #emoji-dialog {
        width: 60;
        max-width: 100%;
        height: 18;
        max-height: 100%;
        padding: 1 1 0 1;
        background: #0b2227;
        border: round #28545a;
    }

    EmojiPicker #emoji-title {
        height: 1;
        color: #5eead4;
        text-style: bold;
        background: #0b2227;
    }

    EmojiPicker #emoji-grid {
        height: 1fr;
        min-height: 3;
        margin-top: 1;
        background: #071418;
        color: #d7e6e8;
        border: round #28545a;
        scrollbar-color: #2f6f73 #071418;
        scrollbar-size-vertical: 1;
    }

    EmojiPicker #emoji-grid:focus {
        border: round #5eead4;
    }

    EmojiPicker #emoji-grid > .datatable--cursor {
        background: #123a3e;
        color: #d7e6e8;
    }

    EmojiPicker #emoji-grid:focus > .datatable--cursor {
        background: #17494d;
        color: #ffffff;
        text-style: bold;
    }

    EmojiPicker #emoji-grid > .datatable--hover {
        background: #123a3e;
    }

    EmojiPicker #emoji-help {
        height: 1;
        margin-top: 1;
        color: #86aeb2;
        background: #0b2227;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("backspace", "remove", "Remove my reaction", show=False),
    ]

    def __init__(self, *, allow_remove: bool = False) -> None:
        super().__init__()
        self.allow_remove = allow_remove

    def compose(self) -> ComposeResult:
        help_text = "Arrows browse | Enter select | Esc cancel"
        if self.allow_remove:
            help_text = "Arrows browse | Enter select | Backspace remove mine | Esc cancel"
        with Vertical(id="emoji-dialog"):
            yield Static(
                Text("Choose an emoji", style="bold #5eead4"),
                id="emoji-title",
                markup=False,
            )
            yield DataTable(
                id="emoji-grid",
                show_header=False,
                show_row_labels=False,
                cursor_type="cell",
                cell_padding=1,
            )
            yield Static(
                Text(help_text, style="#86aeb2"),
                id="emoji-help",
                markup=False,
            )

    def on_mount(self) -> None:
        grid = self.query_one("#emoji-grid", DataTable)
        for _ in range(_EMOJI_COLUMNS):
            grid.add_column("", width=4)
        for start in range(0, len(_EMOJIS), _EMOJI_COLUMNS):
            row = list(_EMOJIS[start : start + _EMOJI_COLUMNS])
            row.extend([""] * (_EMOJI_COLUMNS - len(row)))
            grid.add_row(*row)
        grid.move_cursor(row=0, column=0, animate=False)
        grid.focus()

    def on_data_table_cell_selected(self, event: DataTable.CellSelected) -> None:
        if event.data_table.id != "emoji-grid":
            return
        event.stop()
        if isinstance(event.value, str) and event.value:
            self.dismiss(event.value)

    def action_cancel(self) -> None:
        self.dismiss(None)

    def action_remove(self) -> None:
        if self.allow_remove:
            self.dismiss("")


class ConfirmUnsendDialog(ModalScreen[str | None]):
    """Confirm an unsend for everyone, with Cancel focused by default."""

    CSS = """
    ConfirmUnsendDialog {
        align: center middle;
        background: #071418 80%;
    }

    ConfirmUnsendDialog #unsend-dialog {
        width: 64;
        max-width: 100%;
        height: auto;
        padding: 1 1 0 1;
        background: #0b2227;
        border: round #28545a;
    }

    ConfirmUnsendDialog #unsend-title {
        height: 1;
        color: #fecdd3;
        text-style: bold;
    }

    ConfirmUnsendDialog #unsend-body {
        height: auto;
        max-height: 4;
        margin-top: 1;
        color: #e6f4f3;
        overflow-y: auto;
    }

    ConfirmUnsendDialog #unsend-buttons {
        height: 3;
        margin-top: 1;
        align-horizontal: right;
    }

    ConfirmUnsendDialog #unsend-buttons Button {
        min-width: 14;
        margin-left: 1;
        background: #123a3e;
        color: #d7e6e8;
        border-top: tall #28545a;
        border-bottom: tall #1d4a4f;
        text-style: none;
    }

    ConfirmUnsendDialog #unsend-buttons Button:hover {
        background: #17494d;
        text-style: none;
    }

    ConfirmUnsendDialog #unsend-buttons Button:focus {
        background: #5eead4;
        color: #071418;
        text-style: bold;
        border-top: tall #99f6e4;
        border-bottom: tall #2f6f73;
    }

    ConfirmUnsendDialog #unsend-buttons Button:focus:hover {
        background: #99f6e4;
        text-style: bold;
    }

    ConfirmUnsendDialog #unsend-buttons Button.-active {
        background: #2f6f73;
        text-style: none;
    }

    ConfirmUnsendDialog #cancel {
        background: #123a3e;
        color: #d7e6e8;
    }

    ConfirmUnsendDialog #cancel:focus {
        background: #5eead4;
        color: #071418;
        text-style: bold;
    }

    ConfirmUnsendDialog #confirm {
        background: #3b1720;
        color: #fecdd3;
        border-top: tall #7f1d2d;
        border-bottom: tall #4c1d28;
    }

    ConfirmUnsendDialog #confirm:focus {
        background: #fecdd3;
        color: #3b1720;
        text-style: bold;
        border-top: tall #fda4af;
        border-bottom: tall #7f1d2d;
    }

    ConfirmUnsendDialog #confirm:hover {
        background: #4c1d28;
        text-style: none;
    }

    ConfirmUnsendDialog #confirm:focus:hover {
        background: #fda4af;
        text-style: bold;
    }

    ConfirmUnsendDialog #unsend-help {
        height: 1;
        color: #86aeb2;
    }
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    def __init__(self, message: Message) -> None:
        super().__init__()
        self.message = message

    def compose(self) -> ComposeResult:
        from .app import _is_generated_caption, _kind_label

        preview = self.message.text
        kind = self.message.attachment_kind or "file"
        if not preview or _is_generated_caption(preview, kind):
            preview = _kind_label(kind) if self.message.attachment_id else "Unavailable message"
        with Vertical(id="unsend-dialog"):
            yield Static("Unsend for everyone?", id="unsend-title", markup=False)
            yield Static(
                Text(f"{self.message.sender}: {preview}", style="#e6f4f3"),
                id="unsend-body",
                markup=False,
            )
            with Horizontal(id="unsend-buttons"):
                yield Button("Cancel", id="cancel", variant="primary")
                yield Button("Unsend", id="confirm", variant="error")
            yield Static(
                "Enter chooses the focused button | Esc cancel",
                id="unsend-help",
                markup=False,
            )

    def on_mount(self) -> None:
        self.query_one("#cancel", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            event.stop()
            self.dismiss(None)
        elif event.button.id == "confirm":
            event.stop()
            self.dismiss("unsend")

    def action_cancel(self) -> None:
        self.dismiss(None)


class TransferDialog(ModalScreen[str | None]):
    """Ask for and validate an upload path or a new download destination."""

    CSS = """
    TransferDialog {
        align: center middle;
        background: #071418 80%;
    }

    TransferDialog #transfer-dialog {
        width: 60;
        max-width: 100%;
        height: auto;
        max-height: 100%;
        padding: 1 1 0 1;
        background: #0b2227;
        border: round #28545a;
        overflow-y: auto;
    }

    TransferDialog #transfer-title {
        height: 1;
        color: #5eead4;
        text-style: bold;
        background: #0b2227;
        overflow: hidden;
        text-overflow: ellipsis;
    }

    TransferDialog #transfer-recipient {
        height: 1;
        color: #e6f4f3;
        background: #0b2227;
        overflow: hidden;
        text-overflow: ellipsis;
    }

    TransferDialog #transfer-path-label {
        height: 1;
        margin-top: 1;
        color: #86aeb2;
        background: #0b2227;
    }

    TransferDialog #path {
        height: 3;
        background: #0e242a;
        color: #e6f4f3;
        border: round #28545a;
    }

    TransferDialog #path:focus {
        border: round #5eead4;
        background: #103037;
    }

    TransferDialog #transfer-error {
        height: auto;
        min-height: 1;
        max-height: 2;
        padding: 0 1;
        color: #fecdd3;
        background: #3b1720;
        overflow-y: auto;
    }

    TransferDialog #transfer-buttons {
        height: 3;
        margin-top: 1;
        align-horizontal: right;
        background: #0b2227;
    }

    TransferDialog #transfer-buttons Button {
        min-width: 14;
        margin-left: 1;
        background: #123a3e;
        color: #d7e6e8;
        border-top: tall #28545a;
        border-bottom: tall #1d4a4f;
        text-style: none;
    }

    TransferDialog #transfer-buttons Button:hover {
        background: #17494d;
        text-style: none;
    }

    TransferDialog #transfer-buttons Button:focus {
        background: #5eead4;
        color: #071418;
        text-style: bold;
        border-top: tall #99f6e4;
        border-bottom: tall #2f6f73;
    }

    TransferDialog #transfer-buttons Button:focus:hover {
        background: #99f6e4;
        text-style: bold;
    }

    TransferDialog #confirm {
        background: #134e4a;
        color: #99f6e4;
    }

    TransferDialog #confirm:focus {
        background: #5eead4;
        color: #071418;
        text-style: bold;
    }

    TransferDialog #transfer-help {
        height: 1;
        margin-top: 1;
        color: #86aeb2;
        background: #0b2227;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    def __init__(self, kind: str, title: str) -> None:
        super().__init__()
        if kind not in {"image", "file", "save"}:
            raise ValueError("kind must be 'image', 'file', or 'save'")
        self.kind = kind
        self.title = str(title)
        self._action = {
            "image": "Send image",
            "file": "Send file",
            "save": "Save attachment",
        }[kind]

    def compose(self) -> ComposeResult:
        recipient = Text("Recipient: ", style="#86aeb2")
        recipient.append(self.title, style="#e6f4f3")
        with Vertical(id="transfer-dialog"):
            yield Static(
                Text(self._action, style="bold #5eead4"),
                id="transfer-title",
                markup=False,
            )
            yield Static(recipient, id="transfer-recipient", markup=False)
            yield Static(
                Text("Path (spaces and ~ allowed):", style="#86aeb2"),
                id="transfer-path-label",
                markup=False,
            )
            yield Input(
                placeholder="~/attachment.txt",
                id="path",
                select_on_focus=False,
            )
            yield Static(Text(""), id="transfer-error", markup=False)
            with Horizontal(id="transfer-buttons"):
                yield Button("Cancel", id="cancel")
                yield Button(self._action, id="confirm", variant="primary")
            yield Static(
                Text("Enter confirm | Esc cancel", style="#86aeb2"),
                id="transfer-help",
                markup=False,
            )

    def on_mount(self) -> None:
        self.query_one("#path", Input).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "path":
            self.query_one("#transfer-error", Static).update(Text(""))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "path":
            return
        event.stop()
        self._confirm()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            event.stop()
            self.dismiss(None)
        elif event.button.id == "confirm":
            event.stop()
            self._confirm()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _show_error(self, message: str) -> None:
        self.query_one("#transfer-error", Static).update(
            Text(message, style="#fecdd3")
        )

    def _confirm(self) -> None:
        value = self.query_one("#path", Input).value
        if not value.strip():
            self._show_error("Enter a path before confirming.")
            return
        try:
            path = Path(os.path.abspath(os.path.expanduser(value.strip())))
            if self.kind == "save":
                error = self._validate_destination(path)
            else:
                error = self._validate_upload(path)
        except (OSError, RuntimeError, ValueError) as exc:
            self._show_error(f"Invalid path: {exc}")
            return

        if error is not None:
            self._show_error(error)
            return
        self.dismiss(str(path))

    def _validate_upload(self, path: Path) -> str | None:
        try:
            info = path.stat()
        except OSError:
            return f"File does not exist or cannot be accessed: {path}"
        if not stat.S_ISREG(info.st_mode):
            return f"Choose a regular file: {path}"
        if info.st_size > MAX_UPLOAD_BYTES:
            return f"File exceeds the 16 MiB limit: {path}"
        return None

    def _validate_destination(self, path: Path) -> str | None:
        if os.path.lexists(path):
            return f"Destination already exists; choose a new path: {path}"
        if not path.parent.is_dir():
            return f"Destination directory does not exist: {path.parent}"
        return None


__all__ = ["ConfirmUnsendDialog", "EmojiPicker", "TransferDialog"]
