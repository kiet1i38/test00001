"""Attachment staging model, per-chat store, and staging strip widgets.

Staged attachments are files the user has chosen (via F3/F4, clipboard
paste, or drag-and-drop) but not yet sent.  The store tracks them per
chat thread, the widgets render a compact strip above the composer, and
temp files from the clipboard are cleaned up on removal.  Real user
files are never deleted.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from PIL import Image as PILImage
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, HorizontalScroll, Vertical
from textual.widgets import Static

from .actions import MAX_UPLOAD_BYTES, validate_upload_path
from .attachment_rows import format_size, middle_truncate, sanitize_display_name
from .clipboard import (
    ClipboardTempStore,
    is_f3_image_file,
    is_previewable_image_file,
)
from .media import MediaError, load_image_safely
from .models import BackendClosedError

MAX_STAGED_ATTACHMENTS = 10

_MAX_BATCH_REFUSAL = "At most 10 attachments can be staged at once."

VIEW_ONCE_MODES = ("", "once", "replay")

# MP4 brands the native helper refuses for view-once (HEIC/AVIF/M4A etc.).
_MP4_EXCLUDED_BRANDS = frozenset(
    {
        b"heic", b"heif", b"heix", b"hevc", b"hevx", b"heim", b"heis",
        b"hevm", b"hevs", b"mif1", b"msf1", b"avif", b"avis", b"M4A ",
    }
)


def next_view_once_mode(mode: str) -> str:
    """Cycle normal -> once -> replay -> normal; unknown modes become normal."""
    try:
        index = VIEW_ONCE_MODES.index(mode)
    except ValueError:
        return ""
    return VIEW_ONCE_MODES[(index + 1) % len(VIEW_ONCE_MODES)]


def sniff_view_once_kind_bytes(head: bytes) -> str:
    """Return "photo", "video", or "" for the given leading bytes.

    Mirrors the native helper's view-once rules, which look at content,
    never the file extension: JPEG, PNG and WebP photos and MP4 video are
    eligible; GIF and everything else are not.  ``head`` should hold at
    most the first 512 bytes, matching what the helper's content
    sniffing considers.
    """
    if head.startswith(b"\xff\xd8\xff") or head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "photo"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "photo"
    if len(head) >= 16 and head[4:8] == b"ftyp":
        box_size = int.from_bytes(head[:4], "big")
        if 16 <= box_size <= len(head) and box_size % 4 == 0:
            payload = head[8:box_size]
            brands = [
                payload[offset : offset + 4]
                for offset in range(0, len(payload), 4)
                if offset != 4  # minor version, not a brand
            ]
            if (
                brands
                and not any(brand in _MP4_EXCLUDED_BRANDS for brand in brands)
                and any(brand[:3] == b"mp4" for brand in brands)
            ):
                return "video"
    return ""


def sniff_view_once_kind(path: Path) -> str:
    """Return "photo", "video", or "" by sniffing the file's leading bytes."""
    try:
        with path.open("rb") as handle:
            head = handle.read(512)
    except OSError:
        return ""
    return sniff_view_once_kind_bytes(head)


@dataclass
class StagedAttachment:
    """One file staged for sending in a chat thread."""

    item_id: int
    path: Path
    display_name: str
    size_bytes: int
    send_as_image: bool  # True only for pictures F3 accepts (JPEG/PNG)
    has_thumbnail: bool  # True for previewable pictures (JPEG/PNG/WebP/GIF)
    view_once: str = ""  # "", "once", or "replay"
    view_once_eligible: bool = False  # content sniff says JPEG/PNG/WebP/MP4
    view_once_kind: str = ""  # "photo" or "video" when eligible
    is_temp: bool = False
    thumbnail: PILImage.Image | None = None


def is_unconfirmed_send_error(exc: Exception) -> bool:
    """True when a send failure left the delivery state unknown.

    Confirmed backend error responses are not unconfirmed; timeouts,
    backend-closed errors, and explicit unconfirmed flags are.
    """
    if getattr(exc, "response_error", False) and not getattr(exc, "unconfirmed", False):
        return False
    if getattr(exc, "unconfirmed", False) or getattr(exc, "timed_out", False):
        return True
    if isinstance(exc, BackendClosedError):
        return True
    if "unconfirmed" in str(exc).casefold():
        return True
    return False


def load_thumbnail_image(
    path: Path, *, max_size: tuple[int, int] = (128, 128)
) -> PILImage.Image | None:
    """Decode a tiny in-memory thumbnail, or None on any failure."""
    try:
        img = load_image_safely(path)
        img.thumbnail(max_size)
        return img
    except (MediaError, OSError, ValueError):
        return None


SUMMARY_STYLE = "#86aeb2"
SUMMARY_MODE_STYLE = "bold #fbbf24"


def staged_summary(
    items: Sequence[StagedAttachment], *, encrypted: bool, budget: int = 40
) -> Text:
    """One-line summary of the staged items for the strip's summary label.

    The item count always shows; view-once modes are listed only in
    encrypted chats, where they can actually be sent, and only once a mode
    is set, so a mixed batch is obvious at a glance.  ``budget`` is the
    widest text that still fits the strip: when the mode list would not
    fit, the count alone is shown rather than a clipped line.
    """
    total = len(items)
    head = f"{total} item" if total == 1 else f"{total} items"
    if not encrypted or total == 0:
        return Text(head, style=SUMMARY_STYLE)
    once = sum(1 for item in items if item.view_once == "once")
    replay = sum(1 for item in items if item.view_once == "replay")
    if not once and not replay:
        return Text(head, style=SUMMARY_STYLE)
    normal = total - once - replay
    parts: list[tuple[str, str]] = []
    if once:
        parts.append((f"{once} once", SUMMARY_MODE_STYLE))
    if replay:
        parts.append((f"{replay} replay", SUMMARY_MODE_STYLE))
    if normal:
        parts.append((f"{normal} normal", SUMMARY_STYLE))
    detail = ", ".join(label for label, _ in parts)
    if len(f"{head}: {detail}") > max(1, budget):
        return Text(head, style=SUMMARY_STYLE)
    text = Text(f"{head}: ", style=SUMMARY_STYLE)
    for position, (label, style) in enumerate(parts):
        if position:
            text.append(", ", style=SUMMARY_STYLE)
        text.append(label, style=style)
    return text


class StagingStore:
    """Per-thread store of staged attachments with temp-file cleanup."""

    def __init__(self, temp_store: ClipboardTempStore | None = None) -> None:
        self.temp_store = (
            temp_store if temp_store is not None else ClipboardTempStore()
        )
        self._by_thread: dict[str, list[StagedAttachment]] = {}
        self._next_id = 0

    def items(self, thread_id: str | None) -> list[StagedAttachment]:
        """Shallow copy of the staged items for one thread."""
        if thread_id is None:
            return []
        return list(self._by_thread.get(thread_id, ()))

    def has_items(self, thread_id: str | None) -> bool:
        if thread_id is None:
            return False
        return len(self._by_thread.get(thread_id, ())) >= 1

    def get_item(self, thread_id: str, item_id: int) -> StagedAttachment | None:
        for item in self._by_thread.get(thread_id, ()):
            if item.item_id == item_id:
                return item
        return None

    def stage_paths(
        self,
        thread_id: str,
        paths: Sequence[Path],
        *,
        temp_paths: set[Path] | None = None,
    ) -> tuple[list[StagedAttachment], list[str]]:
        """Stage existing file paths; returns (added items, refusal reasons).

        Temp paths that cannot be staged are deleted from the temp store.
        Real user files are never deleted.
        """
        temp_set = temp_paths or set()
        bucket = self._by_thread.setdefault(thread_id, [])
        added: list[StagedAttachment] = []
        refusals: list[str] = []
        limit_refused = False
        for raw_path in paths:
            is_temp = raw_path in temp_set
            if len(bucket) >= MAX_STAGED_ATTACHMENTS:
                if is_temp:
                    self.temp_store.delete_file(raw_path)
                if not limit_refused:
                    refusals.append(_MAX_BATCH_REFUSAL)
                    limit_refused = True
                continue
            error = validate_upload_path(raw_path)
            if error is not None:
                if is_temp:
                    self.temp_store.delete_file(raw_path)
                refusals.append(error)
                continue
            size_bytes = raw_path.stat().st_size
            send_as_image = is_f3_image_file(raw_path)
            has_thumbnail = is_previewable_image_file(raw_path)
            view_once_kind = sniff_view_once_kind(raw_path)
            display_name = sanitize_display_name(raw_path.name) or "attachment"
            self._next_id += 1
            item = StagedAttachment(
                item_id=self._next_id,
                path=raw_path,
                display_name=display_name,
                size_bytes=size_bytes,
                send_as_image=send_as_image,
                has_thumbnail=has_thumbnail,
                view_once_eligible=bool(view_once_kind),
                view_once_kind=view_once_kind,
                is_temp=is_temp,
            )
            bucket.append(item)
            added.append(item)
        if not bucket:
            self._by_thread.pop(thread_id, None)
        return added, refusals

    def stage_clipboard_image(
        self, thread_id: str, data: bytes, mime_type: str
    ) -> tuple[StagedAttachment | None, str | None]:
        """Write clipboard bytes to a temp file and stage the result."""
        if len(self._by_thread.get(thread_id, ())) >= MAX_STAGED_ATTACHMENTS:
            return None, _MAX_BATCH_REFUSAL
        if not data:
            return None, "Clipboard image is empty."
        if len(data) > MAX_UPLOAD_BYTES:
            return None, "Clipboard image exceeds the 16 MiB limit."
        path = self.temp_store.write_image(data, mime_type)
        added, refusals = self.stage_paths(thread_id, [path], temp_paths={path})
        if added:
            return added[0], None
        return (
            None,
            refusals[0] if refusals else "Clipboard image could not be staged.",
        )

    def _release_item(self, item: StagedAttachment) -> None:
        """Close the thumbnail and delete temp files; never touch real files."""
        if item.thumbnail is not None:
            try:
                item.thumbnail.close()
            except Exception:
                pass
            item.thumbnail = None
        if item.is_temp:
            self.temp_store.delete_file(item.path)

    def remove_item(self, thread_id: str, item_id: int) -> StagedAttachment | None:
        bucket = self._by_thread.get(thread_id)
        if not bucket:
            return None
        for index, item in enumerate(bucket):
            if item.item_id == item_id:
                removed = bucket.pop(index)
                self._release_item(removed)
                if not bucket:
                    self._by_thread.pop(thread_id, None)
                return removed
        return None

    def pop_last(self, thread_id: str) -> StagedAttachment | None:
        bucket = self._by_thread.get(thread_id)
        if not bucket:
            return None
        item = bucket.pop()
        self._release_item(item)
        if not bucket:
            self._by_thread.pop(thread_id, None)
        return item

    def pop_first(self, thread_id: str) -> StagedAttachment | None:
        bucket = self._by_thread.get(thread_id)
        if not bucket:
            return None
        item = bucket.pop(0)
        self._release_item(item)
        if not bucket:
            self._by_thread.pop(thread_id, None)
        return item

    def clear_thread(self, thread_id: str) -> int:
        bucket = self._by_thread.pop(thread_id, None)
        if not bucket:
            return 0
        for item in bucket:
            self._release_item(item)
        return len(bucket)

    def clear_all(self) -> None:
        for bucket in self._by_thread.values():
            for item in bucket:
                self._release_item(item)
        self._by_thread.clear()
        self.temp_store.cleanup()

    def set_thumbnail(
        self, thread_id: str, item_id: int, image: PILImage.Image | None
    ) -> bool:
        """Assign a decoded thumbnail; closes any previous one.

        Returns False (and closes the passed image) when the item is gone.
        """
        item = self.get_item(thread_id, item_id)
        if item is None:
            if image is not None:
                try:
                    image.close()
                except Exception:
                    pass
            return False
        if item.thumbnail is not None:
            try:
                item.thumbnail.close()
            except Exception:
                pass
        item.thumbnail = image
        return True

    def set_view_once_mode(self, thread_id: str, item_id: int, mode: str) -> bool:
        """Set one eligible item's view-once mode; False when not possible."""
        if mode not in VIEW_ONCE_MODES:
            return False
        item = self.get_item(thread_id, item_id)
        if item is None or not item.view_once_eligible:
            return False
        item.view_once = mode
        return True


class StagedRemoveButton(Static):
    """A tiny x button that removes one staged item on click."""

    can_focus = False

    DEFAULT_CSS = """
    StagedRemoveButton {
        width: 3;
        height: 1;
        color: #fecdd3;
        text-style: bold;
        content-align: center middle;
    }
    StagedRemoveButton:hover {
        background: #3b1720;
    }
    """

    def __init__(
        self,
        item_id: int,
        on_remove: Callable[[int], None],
        **kwargs,
    ) -> None:
        super().__init__(Text("×", style="bold #fecdd3"), markup=False, **kwargs)
        self.item_id = item_id
        self._on_remove = on_remove

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self._on_remove(self.item_id)


class StagedViewOnceLabel(Static):
    """Clickable view-once mode label on an eligible staged chip."""

    can_focus = False

    DEFAULT_CSS = """
    StagedViewOnceLabel {
        width: auto;
        height: 1;
        padding: 0 1;
        color: #86aeb2;
    }
    StagedViewOnceLabel.view-once-active {
        color: #fbbf24;
        text-style: bold;
    }
    StagedViewOnceLabel:hover {
        background: #3b1720;
    }
    """

    def __init__(
        self,
        item_id: int,
        mode: str,
        on_cycle: Callable[[int], None],
        **kwargs,
    ) -> None:
        text = f"view: {mode if mode else 'normal'}"
        style = "bold #fbbf24" if mode else "#86aeb2"
        super().__init__(Text(text, style=style), markup=False, **kwargs)
        self.item_id = item_id
        self._on_cycle = on_cycle
        self.set_class(bool(mode), "view-once-active")

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self._on_cycle(self.item_id)


class StagedItemWidget(Horizontal):
    """One compact chip for a staged attachment in the staging strip."""

    can_focus = False

    DEFAULT_CSS = """
    StagedItemWidget {
        width: auto;
        height: auto;
        max-height: 3;
        padding: 0 1;
        background: #0e242a;
        border: none;
        border-left: tall #28545a;
        margin-right: 1;
    }
    StagedItemWidget .staged-thumb {
        height: 3;
        width: 6;
    }
    StagedItemWidget .staged-meta {
        width: auto;
        height: auto;
        padding: 0 1;
        color: #d7e6e8;
    }
    StagedItemWidget .staged-stack {
        width: auto;
        height: auto;
    }
    StagingStrip.compact StagedItemWidget {
        height: 1;
        max-height: 1;
        border: none;
        padding: 0 1;
    }
    StagingStrip.compact StagedItemWidget .staged-meta {
        height: 1;
    }
    """

    def __init__(
        self,
        item: StagedAttachment,
        *,
        image_widget_cls: type,
        on_remove: Callable[[int], None],
        on_cycle_view_once: Callable[[int], None] | None = None,
        compact: bool = False,
        narrow: bool = False,
        encrypted: bool = False,
    ) -> None:
        super().__init__()
        self.item_id = item.item_id
        self._item = item
        self._image_widget_cls = image_widget_cls
        self._on_remove = on_remove
        self._on_cycle_view_once = on_cycle_view_once
        self._compact = compact
        self._name_budget = 16 if narrow else 24
        self._has_thumb_slot = item.has_thumbnail and not compact
        self._thumb_widget: object | None = None
        # View once only works in encrypted chats, so the mode label is
        # offered there; a mode already set stays visible everywhere.
        self._show_view_label = encrypted or bool(item.view_once)

    def compose(self) -> ComposeResult:
        item = self._item
        view_label = None
        if (
            item.view_once_eligible
            and self._show_view_label
            and self._on_cycle_view_once is not None
        ):
            view_label = StagedViewOnceLabel(
                item.item_id,
                item.view_once,
                self._on_cycle_view_once,
                classes="staged-view",
            )
        if self._has_thumb_slot:
            thumb = self._image_widget_cls(
                item.thumbnail,
                placeholder_text="▣",
                classes="staged-thumb",
            )
            self._thumb_widget = thumb
            yield thumb
            meta = Text(
                f"{middle_truncate(item.display_name, self._name_budget)}\n"
                f"{format_size(item.size_bytes)}"
            )
            if view_label is not None:
                # Stack the mode label under the name/size lines: the chip
                # keeps its 3-row thumbnail height and almost its old width.
                yield Vertical(
                    Static(meta, classes="staged-meta", markup=False),
                    view_label,
                    classes="staged-stack",
                )
            else:
                yield Static(meta, classes="staged-meta", markup=False)
            yield StagedRemoveButton(
                item.item_id, self._on_remove, classes="staged-remove"
            )
        else:
            icon = "▣ " if item.has_thumbnail else "▤ "
            label = Text(
                f"{icon}"
                f"{middle_truncate(item.display_name, self._name_budget)}"
                f" ({format_size(item.size_bytes)})"
            )
            yield Static(label, classes="staged-meta", markup=False)
            if view_label is not None:
                yield view_label
            yield StagedRemoveButton(
                item.item_id, self._on_remove, classes="staged-remove"
            )

    def update_thumbnail(self, image: PILImage.Image | None) -> None:
        """Push a newly decoded thumbnail into the existing image slot."""
        if self._thumb_widget is not None and image is not None:
            if getattr(self._thumb_widget, "_image", None) is image:
                return
            set_media = getattr(self._thumb_widget, "set_media", None)
            if callable(set_media):
                set_media(image)


class StagingStrip(HorizontalScroll):
    """A horizontal strip of staged-attachment chips above the composer.

    Visibility and height-mode classes (``visible``, ``compact``,
    ``has-thumbs``) are managed by :meth:`sync`, which returns True when
    they changed so the caller can preserve the bottom scroll pin.

    A docked summary label always stays on screen, so the number of staged
    items (and their view-once modes) is readable even when the chips are
    scrolled or clipped.
    """

    can_focus = False

    DEFAULT_CSS = """
    StagingStrip {
        display: none;
        height: auto;
        max-height: 3;
        scrollbar-size-horizontal: 0;
        background: #071418;
        padding: 0 1;
    }
    StagingStrip.visible {
        display: block;
    }
    StagingStrip.has-thumbs {
        max-height: 3;
    }
    StagingStrip.compact {
        max-height: 1;
    }
    StagingStrip #staged-summary {
        dock: left;
        width: auto;
        height: 100%;
        background: #071418;
        padding: 0 1 0 0;
        color: #86aeb2;
    }
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._item_widgets: dict[int, StagedItemWidget] = {}
        self._rendered_signature: tuple = ()
        self._item_ids: tuple[int, ...] = ()
        # The summary label is mounted once and only re-texted afterwards,
        # so a re-render can never collide with a copy still being removed.
        self._summary_widget: Static | None = None

    def sync(
        self,
        items: Sequence[StagedAttachment],
        *,
        image_widget_cls: type,
        on_remove: Callable[[int], None],
        on_cycle_view_once: Callable[[int], None] | None = None,
        compact: bool = False,
        narrow: bool = False,
        encrypted: bool = False,
        summary_budget: int = 40,
    ) -> bool:
        """Reconcile the strip with the current items.

        ``encrypted`` is the open chat's flag: the view-once mode label is
        offered only there, so a change of the flag re-renders the chips.
        ``summary_budget`` is the widest summary text that still fits.

        Returns True when visibility or height-mode changed.
        """
        if not items:
            was_visible = self.has_class("visible")
            self.set_class(False, "visible")
            self.set_class(False, "compact")
            self.set_class(False, "has-thumbs")
            chips = self._chip_widgets()
            if chips:
                self._item_widgets.clear()
                self.remove_children(chips)
            self._rendered_signature = ()
            self._item_ids = ()
            return was_visible

        has_thumbs = (not compact) and any(item.has_thumbnail for item in items)
        was_visible = self.has_class("visible")
        was_thumbs = self.has_class("has-thumbs")
        was_compact = self.has_class("compact")
        self.set_class(True, "visible")
        self.set_class(compact, "compact")
        self.set_class(has_thumbs, "has-thumbs")

        summary = staged_summary(
            items, encrypted=encrypted, budget=summary_budget
        )
        if has_thumbs:  # three rows tall: stack it so the chips keep the width
            summary = Text("\n").join(p for h in summary.split(": ") for p in h.split(", "))
        sig = (
            compact,
            narrow,
            encrypted,
            summary.plain,
            tuple(summary.spans),
            tuple(
                (i.item_id, i.display_name, i.size_bytes, i.has_thumbnail, i.view_once)
                for i in items
            ),
        )
        if sig != self._rendered_signature:
            chips = self._chip_widgets()
            if chips:
                self.remove_children(chips)
            self._item_widgets.clear()
            widgets = [
                StagedItemWidget(
                    item,
                    image_widget_cls=image_widget_cls,
                    on_remove=on_remove,
                    on_cycle_view_once=on_cycle_view_once,
                    compact=compact,
                    narrow=narrow,
                    encrypted=encrypted,
                )
                for item in items
            ]
            if self._summary_widget is None:
                self._summary_widget = Static(
                    summary, id="staged-summary", markup=False
                )
                self.mount(self._summary_widget, *widgets)
            else:
                self._summary_widget.update(summary)
                self.mount(*widgets)
            for widget in widgets:
                self._item_widgets[widget.item_id] = widget
            self._rendered_signature = sig
        else:
            # Signature unchanged: push any newly ready thumbnails in place.
            for item in items:
                if item.thumbnail is not None:
                    widget = self._item_widgets.get(item.item_id)
                    if widget is not None:
                        widget.update_thumbnail(item.thumbnail)

        item_ids = tuple(item.item_id for item in items)
        if any(item_id not in self._item_ids for item_id in item_ids):
            # Bring a newly staged chip into view instead of hiding it past
            # the right edge.
            self.call_after_refresh(self._reveal_newest_chip)
        self._item_ids = item_ids

        return (not was_visible) or (was_thumbs != has_thumbs) or (
            was_compact != compact
        )

    def _chip_widgets(self) -> list[StagedItemWidget]:
        return [
            widget
            for widget in self.children
            if isinstance(widget, StagedItemWidget)
        ]

    def _reveal_newest_chip(self) -> None:
        if not self.is_attached or self.max_scroll_x <= 0:
            return
        self.scroll_to(x=self.max_scroll_x, animate=False)

    # The strip only scrolls sideways, so the wheel moves the chips rather
    # than bubbling up and scrolling the conversation.
    def _on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        if self._scroll_strip(forward=True):
            event.stop()

    def _on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        if self._scroll_strip(forward=False):
            event.stop()

    def _scroll_strip(self, *, forward: bool) -> bool:
        if not self.is_attached or self.max_scroll_x <= 0:
            return False
        step = 4 if forward else -4
        current = self.scroll_offset.x
        target = min(max(0, current + step), self.max_scroll_x)
        if target == current:
            return False
        self.scroll_to(x=target, animate=False)
        return True

    def update_item_thumbnail(
        self, item_id: int, image: PILImage.Image | None
    ) -> None:
        """Forward a decoded thumbnail to one item widget."""
        widget = self._item_widgets.get(item_id)
        if widget is not None:
            widget.update_thumbnail(image)


__all__ = [
    "MAX_STAGED_ATTACHMENTS",
    "VIEW_ONCE_MODES",
    "StagedAttachment",
    "StagedItemWidget",
    "StagedRemoveButton",
    "StagedViewOnceLabel",
    "StagingStrip",
    "StagingStore",
    "is_unconfirmed_send_error",
    "load_thumbnail_image",
    "next_view_once_mode",
    "sniff_view_once_kind",
    "sniff_view_once_kind_bytes",
    "staged_summary",
]
