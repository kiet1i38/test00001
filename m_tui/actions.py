"""Modal emoji and attachment actions for the messenger interface."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Awaitable, Callable
from pathlib import Path

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Input, Static

from .models import Message, RestoreResult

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
        from .media_group import _is_generated_caption
        from .rendering.labels import _kind_label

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


_COMPOUND_EXTENSIONS = (
    ".tar.gz",
    ".tar.bz2",
    ".tar.xz",
    ".tar.zst",
    ".tar.lz4",
)
_NUMBERED_NAME_RE = re.compile(r"^(.*) \((\d+)\)((?:\.[^/]*)?)$")


def _absolute_path(path: str | os.PathLike[str]) -> Path:
    return Path(os.path.abspath(os.path.expanduser(os.fspath(path))))


def display_path(path: str | os.PathLike[str]) -> str:
    """Show an absolute path with ~ when it is inside the current home."""
    absolute = _absolute_path(path)
    home = _absolute_path(Path.home())
    try:
        relative = absolute.relative_to(home)
    except ValueError:
        return str(absolute)
    if relative == Path("."):
        return "~"
    return f"~/{relative.as_posix()}"


def _parse_downloads_value(value: str, home: Path, *, allow_tilde: bool) -> Path | None:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1].strip()
    elif value.startswith(("'", '"')) or value.endswith(("'", '"')):
        return None
    if not value or any(ord(char) < 32 for char in value):
        return None
    if value == "$HOME":
        return home
    if value.startswith("$HOME/"):
        return _absolute_path(home / value[len("$HOME/"):])
    if allow_tilde and value == "~":
        return home
    if allow_tilde and value.startswith("~/"):
        return _absolute_path(home / value[2:])
    candidate = Path(value)
    if not candidate.is_absolute():
        return None
    return _absolute_path(candidate)


def _configured_downloads_folder(home: Path) -> Path | None:
    configured = os.environ.get("XDG_CONFIG_HOME")
    config_home = (
        _absolute_path(configured) if configured else home / ".config"
    )
    try:
        with (config_home / "user-dirs.dirs").open(
            "r", encoding="utf-8"
        ) as stream:
            contents = stream.read(65536)
    except (OSError, UnicodeError):
        return None
    for line in contents.splitlines():
        key, separator, value = line.partition("=")
        if separator and key.strip() == "XDG_DOWNLOAD_DIR":
            return _parse_downloads_value(value, home, allow_tilde=False)
    return None


def downloads_folder() -> Path:
    """Return the existing XDG downloads folder, or home when unavailable."""
    home = _absolute_path(Path.home())
    candidate = None
    environment = os.environ.get("XDG_DOWNLOAD_DIR")
    if environment:
        candidate = _parse_downloads_value(environment, home, allow_tilde=True)
    if candidate is None:
        candidate = _configured_downloads_folder(home)
    if candidate is None:
        candidate = home / "Downloads"
    candidate = _absolute_path(candidate)
    return candidate if candidate.is_dir() else home


def _split_extension(name: str) -> tuple[str, str]:
    lower = name.casefold()
    for extension in _COMPOUND_EXTENSIONS:
        if lower.endswith(extension) and len(name) > len(extension):
            return name[:-len(extension)], name[-len(extension):]
    dot = name.rfind(".")
    if dot > 0:
        return name[:dot], name[dot:]
    return name, ""


def next_free_path(path: str | os.PathLike[str]) -> Path:
    """Return ``path`` or its first free numbered variant, without creating it."""
    candidate = Path(path)
    if not os.path.lexists(candidate):
        return candidate
    match = _NUMBERED_NAME_RE.match(candidate.name)
    if match is not None:
        stem, number, extension = match.groups()
        index = int(number) + 1
    else:
        stem, extension = _split_extension(candidate.name)
        index = 2
    while True:
        numbered = candidate.with_name(f"{stem} ({index}){extension}")
        if not os.path.lexists(numbered):
            return numbered
        index += 1


def validate_upload_path(path: Path) -> str | None:
    """Return an error message when *path* cannot be uploaded, else None."""
    try:
        info = path.stat()
    except OSError:
        return f"File does not exist or cannot be accessed: {path}"
    if not stat.S_ISREG(info.st_mode):
        return f"Choose a regular file: {path}"
    try:
        with path.open("rb"):
            pass
    except OSError:
        return f"File cannot be read: {path}"
    if info.st_size == 0:
        return f"File is empty: {path}"
    if info.st_size > MAX_UPLOAD_BYTES:
        return f"File exceeds the 16 MiB limit: {path}"
    return None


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

    def __init__(
        self,
        kind: str,
        title: str,
        *,
        suggested_name: str | None = None,
        suggested_path: str | None = None,
        downloads_dir: Path | None = None,
        note: str = "",
    ) -> None:
        super().__init__()
        if kind not in {"image", "file", "save"}:
            raise ValueError("kind must be 'image', 'file', or 'save'")
        self.kind = kind
        self.title = str(title)
        self._suggested_name = suggested_name
        self._downloads_dir = (
            _absolute_path(downloads_dir)
            if downloads_dir is not None
            else downloads_folder()
            if kind == "save"
            else None
        )
        self._suggested_path = suggested_path
        if kind == "save" and suggested_path is None and suggested_name:
            self._suggested_path = display_path(
                next_free_path(self._downloads_dir / Path(suggested_name).name)
            )
        self._note = note
        # The Input posts a Changed message for its initial value after
        # mount; treat it as programmatic so it cannot clear the note.
        self._programmatic_path_change = bool(
            self._suggested_path or (kind != "save" and suggested_name)
        )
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
            path_label = (
                "Path (bare names save in Downloads):"
                if self.kind == "save"
                else "Path (spaces and ~ allowed):"
            )
            yield Static(
                Text(path_label, style="#86aeb2"),
                id="transfer-path-label",
                markup=False,
            )
            if self.kind == "save":
                placeholder = f"{display_path(self._downloads_dir)}/photo.jpg"
                value = self._suggested_path or ""
            else:
                placeholder = "~/attachment.txt"
                value = f"~/{self._suggested_name}" if self._suggested_name else ""
            yield Input(
                placeholder=placeholder,
                id="path",
                select_on_focus=False,
                value=value,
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
        if self._note:
            self._show_error(self._note)

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "path":
            return
        if self._programmatic_path_change:
            self._programmatic_path_change = False
            return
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
        value = self.query_one("#path", Input).value.strip()
        if not value:
            self._show_error("Enter a path before confirming.")
            return
        if (
            self.kind == "save"
            and os.path.dirname(value) == ""
            and value != "~"
        ):
            value = os.path.join(os.fspath(self._downloads_dir), value)
        try:
            path = Path(os.path.abspath(os.path.expanduser(value)))
            if self.kind == "save" and path.is_dir():
                # An existing folder is never renumbered; the field stays
                # as typed and the user must add a file name.
                self._show_error("That is a folder; add a file name.")
                return
            if self.kind == "save" and os.path.lexists(path):
                replacement = next_free_path(path)
                path_input = self.query_one("#path", Input)
                self._programmatic_path_change = True
                path_input.value = display_path(replacement)
                self._show_error(
                    f"That name is taken; press Enter to save as {replacement.name}"
                )
                return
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
        return validate_upload_path(path)

    def _validate_destination(self, path: Path) -> str | None:
        if os.path.lexists(path):
            return f"Destination already exists; choose a new path: {path}"
        if not path.parent.is_dir():
            return f"Destination directory does not exist: {path.parent}"
        return None


class PinDialog(ModalScreen[str | None]):
    """Ask for the 6-digit Messenger PIN to restore encrypted history.

    The dialog never stores, logs, or displays the PIN. The Input value is
    cleared as soon as the submit callback is invoked, and the callback is
    the only path that sends the PIN to the backend. One Enter = one call.

    Returns "success" when the restore succeeded (done/already_done), None
    when cancelled. Wrong PIN, locked, and error states are shown inline
    without closing the dialog.
    """

    CSS = """
    PinDialog { align: center middle; background: #071418 80%; }
    PinDialog #pin-dialog {
        width: 60; max-width: 100%; height: auto;
        padding: 1 1 0 1; background: #0b2227; border: round #28545a;
    }
    PinDialog #pin-title {
        height: 1; color: #5eead4; text-style: bold;
        overflow: hidden; text-overflow: ellipsis;
    }
    PinDialog #pin-explanation {
        height: auto; max-height: 3; margin-top: 1;
        color: #e6f4f3; overflow-y: auto;
    }
    PinDialog #pin-input {
        height: 3; margin-top: 1;
        background: #0e242a; color: #e6f4f3; border: round #28545a;
    }
    PinDialog #pin-input:focus { border: round #5eead4; background: #103037; }
    PinDialog #pin-input:disabled {
        color: #86aeb2; border: round #1d4a4f; background: #0a1b20;
    }
    PinDialog #pin-error {
        height: auto; min-height: 1; max-height: 3; margin-top: 1;
        padding: 0 1; color: #fecdd3; background: #3b1720; overflow-y: auto;
    }
    PinDialog #pin-help {
        height: 1; margin-top: 1; color: #86aeb2;
        overflow: hidden; text-overflow: ellipsis;
    }
    """

    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]

    def __init__(
        self,
        on_submit: Callable[[str], Awaitable[RestoreResult]],
    ) -> None:
        super().__init__()
        self._on_submit = on_submit
        self._submitting = False
        self._locked = False
        self._programmatic_clear = False

    def compose(self) -> ComposeResult:
        with Vertical(id="pin-dialog"):
            yield Static(
                Text("Messenger PIN required", style="bold #5eead4"),
                id="pin-title", markup=False,
            )
            yield Static(
                Text(
                    "Enter your 6-digit Messenger PIN. It is needed once "
                    "on this computer to load older encrypted messages.",
                    style="#e6f4f3",
                ),
                id="pin-explanation", markup=False,
            )
            yield Input(
                placeholder="6-digit PIN",
                id="pin-input",
                password=True,
                max_length=6,
                select_on_focus=False,
            )
            yield Static(Text(""), id="pin-error", markup=False)
            yield Static(
                Text("Enter submit | Esc cancel", style="#86aeb2"),
                id="pin-help", markup=False,
            )

    def on_mount(self) -> None:
        self.query_one("#pin-input", Input).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "pin-input":
            return
        # Digits only: strip anything that is not an ASCII digit.
        filtered = "".join(c for c in event.value if c in "0123456789")
        if filtered != event.value:
            event.input.value = filtered
            return
        if self._programmatic_clear:
            self._programmatic_clear = False
            return
        # Clear any prior error when the user edits.
        if not self._submitting and not self._locked:
            self.query_one("#pin-error", Static).update(Text(""))

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "pin-input":
            return
        event.stop()
        await self._submit()

    def action_cancel(self) -> None:
        if self._submitting:
            return
        self.dismiss(None)

    async def _submit(self) -> None:
        if self._submitting or self._locked:
            return
        pin_input = self.query_one("#pin-input", Input)
        pin = pin_input.value
        if not pin:
            # Ignore a submit with an empty field (e.g. a second Enter
            # queued while the first was in flight and already cleared it).
            return
        if len(pin) != 6 or not pin.isdigit():
            self._show_error("Enter the 6-digit PIN.")
            return
        self._submitting = True
        pin_input.disabled = True
        # Clear the Input and drop the reference immediately; the callback
        # receives the only copy and must not retain it either.
        self._programmatic_clear = True
        pin_input.value = ""
        self.query_one("#pin-error", Static).update(Text(""))
        try:
            result = await self._on_submit(pin)
        except Exception:
            # Do not surface exception details; they could contain the PIN.
            result = RestoreResult(
                status="unavailable",
                reason="It is unknown whether the attempt counted; check Messenger before retrying.",
            )
        finally:
            pin = ""
        self._submitting = False
        await self._handle_result(result)

    async def _handle_result(self, result: RestoreResult) -> None:
        pin_input = self.query_one("#pin-input", Input)
        error = self.query_one("#pin-error", Static)
        if result.status in {"done", "already_done"}:
            self.dismiss("success")
            return
        if result.status == "wrong_pin":
            self._programmatic_clear = True
            pin_input.value = ""
            pin_input.disabled = False
            pin_input.focus()
            attempts = result.attempts_remaining
            suffix = f" {attempts} attempt(s) left." if attempts is not None else ""
            self._show_error(f"Wrong PIN.{suffix}")
            return
        if result.status == "locked":
            self._locked = True
            self._programmatic_clear = True
            pin_input.value = ""
            pin_input.disabled = True
            self._show_error(
                "No attempts left. This must be fixed in Messenger before "
                "history can be loaded here."
            )
            return
        # invalid_pin, unavailable, or error: show the safe reason, clear
        # the field, and let the user decide whether to retry or cancel.
        self._programmatic_clear = True
        pin_input.value = ""
        pin_input.disabled = False
        pin_input.focus()
        reason = result.reason or "The restore could not be completed."
        self._show_error(reason)

    def _show_error(self, message: str) -> None:
        self.query_one("#pin-error", Static).update(
            Text(message, style="#fecdd3")
        )


__all__ = [
    "ConfirmUnsendDialog",
    "EmojiPicker",
    "PinDialog",
    "TransferDialog",
    "display_path",
    "downloads_folder",
    "next_free_path",
    "validate_upload_path",
]
