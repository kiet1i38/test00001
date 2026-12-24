"""Responsive Textual messenger interface."""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.geometry import Offset, Region, Size
from textual.reactive import Reactive
from textual.screen import ModalScreen
from textual.timer import Timer
from textual.widgets import Input, Label, ListItem, ListView, Static

from textual_image.widget import Image as _StockImageWidget
from PIL import Image as PILImage

from .actions import ConfirmUnsendDialog, EmojiPicker, PinDialog, TransferDialog
from . import gc_tune
from .attachment_rows import (
    audio_label,
    audio_row_text,
    caption_attachment_name,
    file_row_text,
    preview_text,
    safe_file_suggestion,
)
from .audio_player import AudioPlayer
from .inline_video import InlineVideoController, InlineVideoWidget
from .media_group import (
    TILE_DEFAULT_WIDTH,
    TILE_HEIGHT,
    TILE_PADDING,
    MediaGroup,
    TileSpec,
    _is_generated_caption,
    compute_media_groups,
    group_counter_text,
)
from .media import (
    MAX_AUTO_DOWNLOAD_BYTES,
    MAX_DECODED_IMAGE_BYTES,
    MediaError,
    build_mpv_args,
    delete_cached_media,
    detect_media_kind,
    extract_poster_frame,
    ffmpeg_available,
    format_duration,
    inline_image_max_px,
    INLINE_IMAGE_HEADROOM,
    load_display_image,
    malloc_trim,
    media_cache_key,
    media_cache_path,
    mpv_available,
    poster_cache_path,
    probe_video_duration,
    probe_video_metadata,
    run_off_ui,
    store_in_cache,
    write_mpv_input_conf,
)
from .models import (
    Backend,
    Conversation,
    HistoryResult,
    Message,
    ReplyTo,
    RestoreResult,
)


def _kitty_graphics_supported() -> bool:
    """True when textual-image detected the kitty graphics protocol."""
    from textual_image.renderable import Image as _AutoRenderable
    from textual_image.renderable.tgp import Image as _TGPRenderable
    return _AutoRenderable is _TGPRenderable


def _safe_tgp_delete(image_id: int) -> str:
    from textual_image._terminal import prepare_terminal_sequence

    return prepare_terminal_sequence(
        f"\x1b_Ga=d,d=I,i={image_id},q=2\x1b\\"
    )


def _install_safe_tgp_cleanup(renderable: object, app: App[None]) -> None:
    """Replace textual-image's ambiguous delete with id-scoped deletion."""
    if renderable is None or getattr(renderable, "_m_tui_safe_cleanup", False):
        return
    if not hasattr(renderable, "terminal_image_id"):
        return

    def cleanup() -> None:
        image_id = getattr(renderable, "terminal_image_id", None)
        if not image_id:
            return
        sequence = _safe_tgp_delete(int(image_id))
        driver = getattr(app, "_driver", None)
        if driver is not None:
            try:
                driver.write(sequence)
                driver.flush()
            except Exception:
                pass
        else:
            # Before Textual owns a driver, retain textual-image's output
            # path but with the corrected, id-scoped delete arguments.
            from textual_image.renderable.tgp import _send_tgp_message
            _send_tgp_message(a="d", d="I", i=int(image_id), q=2)
        renderable.terminal_image_id = None

    renderable.cleanup = cleanup  # type: ignore[attr-defined]
    renderable._m_tui_safe_cleanup = True  # type: ignore[attr-defined]


def _cleanup_image_widget(widget: ImageWidget | None) -> None:
    if widget is None:
        return
    renderable = getattr(widget, "_renderable", None)
    if renderable is not None:
        try:
            renderable.cleanup()
        except Exception:
            pass


class ImageWidget(_StockImageWidget, Renderable=_StockImageWidget._Renderable):
    """Stock image widget whose TGP renderables use safe id deletion."""

    def render(self):
        renderable = super().render()
        try:
            _install_safe_tgp_cleanup(renderable, self.app)
        except Exception:
            # A renderable without an active app can still use the library's
            # non-TGP renderers; TGP cleanup is installed on the next render.
            pass
        return renderable

    def on_unmount(self) -> None:
        _cleanup_image_widget(self)


# Single base characters that have an emoji variation sequence (U+FE0F) but
# default to text presentation. Messenger sometimes sends these without the
# variation selector, causing terminals to render them as monochrome text
# with mismatched measured/drawn widths. For DISPLAY ONLY, we append U+FE0F.
_TEXT_PRESENTATION_DEFAULTS = frozenset(
    "❤☺☹✌☝✏☠♥✔☀⚡✈☎⏰⌚⌛⎈➰➿⬛⬜"
)


def _display_emoji(emoji: str) -> str:
    """Normalize an emoji for display by appending U+FE0F where needed.

    Only affects single base characters that default to text presentation.
    Sequences already containing FE0F, ZWJ, skin tones, flags, or keycaps
    are left unchanged. The model value is never modified.
    """
    if len(emoji) != 1:
        return emoji
    if emoji in _TEXT_PRESENTATION_DEFAULTS:
        return emoji + "\ufe0f"
    return emoji


# Generated attachment caption prefixes live in media_group (shared with the
# grouping logic); _is_generated_caption is re-exported here for callers.


def _kind_label(kind: str, detected: str = "") -> str:
    """Human-readable label for an attachment kind."""
    if detected == "gif" or kind == "gif":
        return "GIF"
    if kind == "video" or detected == "video":
        return "Video"
    if kind == "image" or detected == "image":
        return "Photo"
    return "Attachment"


_MAX_MEDIA_DOWNLOAD_ATTEMPTS = 3
_MEDIA_WORK_WINDOW = 36
_UNKNOWN_ATTACHMENT_ERROR = "unknown attachment for this conversation"


def _is_unknown_attachment_error(error: Exception) -> bool:
    return _UNKNOWN_ATTACHMENT_ERROR in str(error).casefold()


class InboxListView(ListView):
    """ListView whose positional index can be changed without emitting events."""

    _highlight_suspensions = 0

    def watch_index(self, old_index: int | None, new_index: int | None) -> None:
        if self._highlight_suspensions:
            return
        super().watch_index(old_index, new_index)


class ConversationItem(ListItem):
    """One inbox row which draws its title and preview itself."""

    def __init__(self, conversation: Conversation) -> None:
        self.conversation_id = str(conversation.id)
        self._title = str(conversation.title)
        self._preview = preview_text(str(conversation.preview))
        super().__init__(markup=False)

    @property
    def title_text(self) -> str:
        return self._title

    @property
    def preview_text(self) -> str:
        return self._preview

    def update_conversation(self, conversation: Conversation) -> bool:
        """Update changed text without replacing the row or requesting layout."""
        conversation_id = str(conversation.id)
        title = str(conversation.title)
        preview = preview_text(str(conversation.preview))
        if (
            conversation_id == self.conversation_id
            and title == self._title
            and preview == self._preview
        ):
            return False
        self.conversation_id = conversation_id
        self._title = title
        self._preview = preview
        self.refresh(layout=False)
        return True

    def render(self) -> Text:
        text = Text(end="", no_wrap=True, overflow="ellipsis")
        text.append(self._title, style="bold")
        text.append("\n")
        text.append(self._preview, style="#86aeb2")
        return text


class MessageWidget(Vertical):
    """A single message row: reply quote, sender+text, media, reactions.

    Widgets are keyed by (message_id, attachment_id, occurrence) so albums
    (multiple attachments sharing one message id) each get their own widget.
    """

    def __init__(
        self,
        message: Message,
        *,
        widget_key: tuple[str, str, int],
        selected: bool,
        album_index: int = 0,
        album_size: int = 1,
        media_text: str | None = None,
        media_image: object | None = None,
        media_kind: str = "",
        media_cell_size: tuple[int, int] | None = None,
        tile_mode: bool = False,
    ) -> None:
        super().__init__(classes="message-widget")
        self.message = message
        self.widget_key = widget_key
        self.message_id = widget_key[0]
        self.attachment_id = widget_key[1]
        self._selected = selected
        self._album_index = album_index
        self._album_size = album_size
        self._media_text = media_text
        self._media_image = media_image
        self._media_kind = media_kind
        self._media_cell_size = media_cell_size
        self._tile_mode = tile_mode
        self._image_widget: ImageWidget | None = None
        self._inline_widget: InlineVideoWidget | None = None
        self._hint_widget: Static | None = None
        self._media_placeholder: Static | None = None
        if tile_mode:
            self.add_class("-tile")
            self.set_class(selected, "-tile-selected")
        else:
            self.set_class(selected, "-selected")
        if album_size > 1:
            self.set_class(True, "-album")

    def _size_updated(
        self,
        size: Size,
        virtual_size: Size,
        container_size: Size,
        layout: bool = True,
    ) -> bool:
        """Ignore reflows which leave this message's geometry unchanged."""
        if (
            size == self._size
            and virtual_size == self.virtual_size
            and container_size == self._container_size
        ):
            return False
        return super()._size_updated(size, virtual_size, container_size, layout)

    def on_mount(self) -> None:
        handler = getattr(self.app, "_gc_note_widget_churn", None)
        if handler is not None:
            handler(1)

    def on_unmount(self) -> None:
        handler = getattr(self.app, "_gc_note_widget_churn", None)
        if handler is not None:
            handler(1)

    def compose(self) -> ComposeResult:
        if self._tile_mode:
            yield from self._compose_tile()
            return
        message = self.message
        self._hint_widget = None
        self._image_widget = None
        self._media_placeholder = None
        if message.reply_to is not None:
            yield Static(
                Text(f"Reply to {message.reply_to.sender}: {message.reply_to.text}", style="#86aeb2"),
                classes="reply-quote", markup=False,
            )
        line = Text()
        sender = str(message.sender)
        line.append(sender, style="bold #5eead4" if sender == "You" else "bold #f0abfc")
        if message.unsent:
            line.append("  ")
            line.append("Message unsent", style="dim #86aeb2")
        else:
            text = str(message.text)
            kind = message.attachment_kind or "file"
            # Hide generated captions for image/video; the media speaks for itself.
            if message.attachment_id and _is_generated_caption(text, kind):
                text = ""
            if text:
                line.append("  ")
                line.append(text)
        yield Static(line, classes="message-line", markup=False)
        if (
            self._media_image is not None
            or self._inline_widget is not None
            or self._media_cell_size is not None
        ) and self._media_kind in {"image", "gif", "video"}:
            if self._inline_widget is not None:
                yield self._inline_widget
            elif self._media_image is not None:
                self._image_widget = ImageWidget(self._media_image, classes="message-media")
                if self._media_cell_size is not None:
                    self._image_widget.styles.width = self._media_cell_size[0]
                    self._image_widget.styles.height = self._media_cell_size[1]
                yield self._image_widget
            else:
                placeholder = Static("", classes="message-media media-cull-placeholder")
                placeholder.styles.width = self._media_cell_size[0]
                placeholder.styles.height = self._media_cell_size[1]
                self._media_placeholder = placeholder
                yield placeholder
            if self._media_kind in {"gif", "video"} and self._media_text:
                self._hint_widget = Static(
                    Text(self._media_text, style="#86aeb2"),
                    classes="media-hint",
                    markup=False,
                )
                yield self._hint_widget
        elif self._media_text:
            self._hint_widget = Static(
                Text(self._media_text, style="#86aeb2"),
                classes="media-hint",
                markup=False,
            )
            yield self._hint_widget
        if self._album_size > 1:
            indicator = f"[{self._album_index + 1}/{self._album_size}]"
            yield Static(Text(indicator, style="#527a80"), classes="album-indicator", markup=False)
        if message.reactions and not message.unsent:
            reaction_line = Text("Reactions: ", style="#86aeb2")
            for position, reaction in enumerate(message.reactions):
                if position:
                    reaction_line.append("  ")
                label = f"{_display_emoji(reaction.emoji)} {reaction.count}"
                if reaction.mine:
                    label += " (you)"
                reaction_line.append(label, style="#5eead4" if reaction.mine else "#d7e6e8")
            yield Static(reaction_line, classes="reactions", markup=False)

    def _compose_tile(self) -> ComposeResult:
        """Tile mode: media box, optional play hint and reactions under it.

        No sender line (the group shows one), no album indicator (the group
        shows one counter line).  The media box always has an explicit size
        supplied by the group; a missing picture shows its loading/failed
        text wrapped inside the box.
        """
        message = self.message
        self._hint_widget = None
        self._image_widget = None
        self._media_placeholder = None
        box = self._media_cell_size or (TILE_DEFAULT_WIDTH, TILE_HEIGHT)
        if self._inline_widget is not None:
            yield self._inline_widget
        elif self._media_image is not None:
            self._image_widget = ImageWidget(self._media_image, classes="message-media")
            self._image_widget.styles.width = box[0]
            self._image_widget.styles.height = box[1]
            yield self._image_widget
        else:
            text = self._media_text if self._media_kind == "image" else ""
            placeholder = Static(
                Text(text or "", style="#86aeb2"),
                classes="message-media media-cull-placeholder",
                markup=False,
            )
            placeholder.styles.width = box[0]
            placeholder.styles.height = box[1]
            self._media_placeholder = placeholder
            yield placeholder
        if self._media_kind in {"gif", "video"} and self._media_text:
            self._hint_widget = Static(
                Text(self._media_text, style="#86aeb2"),
                classes="media-hint",
                markup=False,
            )
            self._hint_widget.styles.width = box[0]
            self._hint_widget.styles.height = 1
            yield self._hint_widget
        if message.reactions and not message.unsent:
            reactions = Static(
                self._reactions_text(message), classes="reactions", markup=False
            )
            reactions.styles.width = box[0]
            reactions.styles.height = 1
            yield reactions

    @staticmethod
    def _reactions_text(message: Message) -> Text:
        reaction_line = Text("Reactions: ", style="#86aeb2")
        for position, reaction in enumerate(message.reactions):
            if position:
                reaction_line.append("  ")
            label = f"{_display_emoji(reaction.emoji)} {reaction.count}"
            if reaction.mine:
                label += " (you)"
            reaction_line.append(label, style="#5eead4" if reaction.mine else "#d7e6e8")
        return reaction_line

    def _apply_selected_class(self, selected: bool) -> None:
        """Toggle the selection class; tiles use a border, not a background."""
        if self._tile_mode:
            self.set_class(selected, "-tile-selected")
        else:
            self.set_class(selected, "-selected")

    def update(
        self,
        message: Message,
        *,
        selected: bool,
        album_index: int = 0,
        album_size: int = 1,
        media_text: str | None = None,
        media_image: object | None = None,
        media_kind: str = "",
        media_cell_size: tuple[int, int] | None = None,
    ) -> bool:
        """Update in place. Returns True if a recompose is needed.

        Selection-only changes toggle the class without recomposing.
        Text/reaction changes update Static widgets in place without
        remounting the image widget.
        """
        # Selection-only change: just toggle the class, no recompose.
        if (
            message == self.message
            and media_text == self._media_text
            and media_image is self._media_image
            and media_kind == self._media_kind
            and media_cell_size == self._media_cell_size
            and album_index == self._album_index
            and album_size == self._album_size
        ):
            if selected != self._selected:
                self._selected = selected
                self._apply_selected_class(selected)
            return False

        old_message = self.message
        old_media_image = self._media_image
        old_media_kind = self._media_kind
        old_media_cell_size = self._media_cell_size
        old_album_size = self._album_size

        self.message = message
        self._selected = selected
        self._album_index = album_index
        self._album_size = album_size
        self._media_text = media_text
        self._media_image = media_image
        self._media_kind = media_kind
        self._media_cell_size = media_cell_size
        self._apply_selected_class(selected)
        self.set_class(album_size > 1, "-album")

        # If only text/reactions changed (same media), try in-place update.
        # But if the structure changed (reactions appearing/disappearing,
        # reply_to appearing/disappearing), we need a recompose.
        if media_image is old_media_image and media_kind == old_media_kind:
            structure_changed = (
                (bool(old_message.reactions) != bool(message.reactions))
                or ((old_message.reply_to is None) != (message.reply_to is None))
                or (old_album_size != album_size)
                or (old_media_cell_size != media_cell_size)
                or ((old_message.unsent) != (message.unsent))
            )
            if not structure_changed:
                self._update_text_in_place(old_message, message)
                return False

        # An active player must survive reaction/reply/album changes.  Update
        # the surrounding text and optional rows without recomposing the row.
        if self._inline_widget is not None:
            self._update_text_in_place(old_message, message)
            self._ensure_optional_rows(message)
            return False

        # Media or structure changed: full recompose.
        self.refresh(recompose=True)
        return True

    def set_media_hint_text(self, text: str) -> None:
        """Update only the media hint row, without recomposing the widget.

        Used by the audio player tick so playing audio repaints just its
        own row at most four times a second.
        """
        self._media_text = text
        hint = self._hint_widget
        if hint is not None:
            hint.update(Text(text, style="#86aeb2"))

    def _ensure_optional_rows(self, message: Message) -> None:
        """Add newly appearing rows while an inline player is mounted."""
        if self._tile_mode:
            # Tiles never show a reply quote or album indicator; the group
            # owns those lines.  Reactions appear under the tile.
            if (
                message.reactions
                and not message.unsent
                and not any(child.has_class("reactions") for child in self.children)
            ):
                reactions = Static(
                    self._reactions_text(message), classes="reactions", markup=False
                )
                box = self._media_cell_size or (TILE_DEFAULT_WIDTH, TILE_HEIGHT)
                reactions.styles.width = box[0]
                reactions.styles.height = 1
                self.mount(reactions)
            return
        if message.reply_to is not None and not any(
            child.has_class("reply-quote") for child in self.children
        ):
            quote = Static(
                Text(
                    f"Reply to {message.reply_to.sender}: {message.reply_to.text}",
                    style="#86aeb2",
                ),
                classes="reply-quote",
                markup=False,
            )
            line = next(
                (child for child in self.children if child.has_class("message-line")),
                None,
            )
            self.mount(quote, before=line if line is not None else 0)
        if message.reactions and not message.unsent and not any(
            child.has_class("reactions") for child in self.children
        ):
            reaction_line = Text("Reactions: ", style="#86aeb2")
            for position, reaction in enumerate(message.reactions):
                if position:
                    reaction_line.append("  ")
                label = f"{_display_emoji(reaction.emoji)} {reaction.count}"
                if reaction.mine:
                    label += " (you)"
                reaction_line.append(
                    label, style="#5eead4" if reaction.mine else "#d7e6e8"
                )
            self.mount(
                Static(reaction_line, classes="reactions", markup=False)
            )
        if self._album_size > 1 and not any(
            child.has_class("album-indicator") for child in self.children
        ):
            self.mount(Static(
                Text(
                    f"[{self._album_index + 1}/{self._album_size}]",
                    style="#527a80",
                ),
                classes="album-indicator",
                markup=False,
            ))

    def _update_text_in_place(self, old: Message, new: Message) -> None:
        """Update Static children without remounting the image widget."""
        for child in self.children:
            if not isinstance(child, Static):
                continue
            if child.has_class("message-line"):
                line = Text()
                sender = str(new.sender)
                line.append(sender, style="bold #5eead4" if sender == "You" else "bold #f0abfc")
                if new.unsent:
                    line.append("  ")
                    line.append("Message unsent", style="dim #86aeb2")
                else:
                    text = str(new.text)
                    kind = new.attachment_kind or "file"
                    if new.attachment_id and _is_generated_caption(text, kind):
                        text = ""
                    if text:
                        line.append("  ")
                        line.append(text)
                child.update(line)
            elif child.has_class("reactions"):
                if new.reactions and not new.unsent:
                    reaction_line = Text("Reactions: ", style="#86aeb2")
                    for position, reaction in enumerate(new.reactions):
                        if position:
                            reaction_line.append("  ")
                        label = f"{_display_emoji(reaction.emoji)} {reaction.count}"
                        if reaction.mine:
                            label += " (you)"
                        reaction_line.append(label, style="#5eead4" if reaction.mine else "#d7e6e8")
                    child.update(reaction_line)
                    child.display = True
                else:
                    child.display = False
            elif child.has_class("reply-quote"):
                if new.reply_to is not None:
                    child.update(Text(
                        f"Reply to {new.reply_to.sender}: {new.reply_to.text}",
                        style="#86aeb2",
                    ))
                    child.display = True
                else:
                    child.display = False
            elif child.has_class("media-hint"):
                if self._media_text:
                    child.update(Text(self._media_text, style="#86aeb2"))
                    child.display = True
                else:
                    child.display = False
            elif child.has_class("album-indicator"):
                if self._album_size > 1:
                    child.update(Text(
                        f"[{self._album_index + 1}/{self._album_size}]",
                        style="#527a80",
                    ))
                    child.display = True
                else:
                    child.display = False

    @staticmethod
    def _cleanup_stock_image(widget: ImageWidget | None) -> None:
        _cleanup_image_widget(widget)

    def update_media_hint(self, text: str) -> None:
        """Change only the hint line, never the message or its layout."""
        self._media_text = text
        if self._hint_widget is not None:
            self._hint_widget.update(Text(text, style="#86aeb2"))
            self._hint_widget.display = True
            return
        hint = Static(Text(text, style="#86aeb2"), classes="media-hint", markup=False)
        if self._tile_mode:
            box = self._media_cell_size or (TILE_DEFAULT_WIDTH, TILE_HEIGHT)
            hint.styles.width = box[0]
            hint.styles.height = 1
        self._hint_widget = hint
        if self._tile_mode:
            reactions = next(
                (c for c in self.children if c.has_class("reactions")), None
            )
            if reactions is not None:
                self.mount(hint, before=reactions)
            else:
                self.mount(hint)
        else:
            self.mount(hint)

    def show_inline_player(self, player: InlineVideoWidget, hint: str) -> None:
        """Replace only the poster child, retaining its exact cell box."""
        old = self._image_widget
        self._inline_widget = player
        self._image_widget = None
        self.update_media_hint(hint)
        if old is not None:
            self.mount(player, before=old)
            self._cleanup_stock_image(old)
            old.remove()
        else:
            anchor = self._hint_widget
            self.mount(player, before=anchor if anchor is not None else 0)

    def clear_inline_player(
        self, player: InlineVideoWidget, poster_hint: str
    ) -> None:
        """Remove a player and mount a fresh poster at the same cell size."""
        if self._inline_widget is not player:
            return
        self._inline_widget = None
        player.cleanup()
        self._media_cell_size = (player.cell_width, player.cell_height)
        self._media_placeholder = None
        if self._media_image is not None:
            poster = ImageWidget(self._media_image, classes="message-media")
            poster.styles.width = player.cell_width
            poster.styles.height = player.cell_height
            self._image_widget = poster
            self.mount(poster, before=player)
        else:
            placeholder = Static("", classes="message-media media-cull-placeholder")
            placeholder.styles.width = player.cell_width
            placeholder.styles.height = player.cell_height
            self._media_placeholder = placeholder
            self.mount(placeholder, before=player)
        player.remove()
        self.update_media_hint(poster_hint)

    def set_album_active(self, active: bool) -> None:
        """Mark this widget as the active part of a selected album."""
        self.set_class(active, "-album-active")

    async def _on_click(self, event: events.Click) -> None:
        event.stop()
        handler = getattr(self.app, "_handle_message_click", None)
        if handler is not None:
            handler(self.widget_key, self._album_index)


class ConversationView(VerticalScroll):
    """A focusable, scrollable message list with ID-based selection."""

    can_focus = True

    @property
    def is_pinned(self) -> bool:
        """True while the view follows the newest message."""
        return self.is_anchored and not self._anchor_released

    async def _on_key(self, event: events.Key) -> None:
        handler = getattr(self.app, "_handle_message_log_key", None)
        if handler is not None:
            await handler(event)

    async def _on_click(self, event: events.Click) -> None:
        if event.widget is self:
            self.focus()

    def _on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        """Wheel up: mark user scroll intent and check near-top history load.

        Plain (non-async) method: Textual dispatches the handler of every
        class in the MRO, so the base scroll behavior still runs.  Calling
        super() here would scroll twice.  The history hold is NOT released
        here; _on_conversation_scroll moves it by the scroll delta instead.
        """
        app = self.app
        # Check BEFORE marking intent: the retry gap is measured from the
        # previous input event, not this one.
        checker = getattr(app, "_maybe_load_history_near_top", None)
        if checker is not None:
            checker()
        marker = getattr(app, "_mark_user_scroll_intent", None)
        if marker is not None:
            marker()

    def _on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        """Wheel down: mark user scroll intent."""
        marker = getattr(self.app, "_mark_user_scroll_intent", None)
        if marker is not None:
            marker()

    def _on_scroll_to(self, message) -> None:
        """Scrollbar drag: mark user intent.  Base Widget handler scrolls."""
        marker = getattr(self.app, "_mark_user_scroll_intent", None)
        if marker is not None:
            marker()

    def _on_scroll_up(self, message) -> None:
        """Scrollbar up button: mark user intent.  Base handler scrolls."""
        marker = getattr(self.app, "_mark_user_scroll_intent", None)
        if marker is not None:
            marker()

    def _on_scroll_down(self, message) -> None:
        """Scrollbar down button: mark user intent.  Base handler scrolls."""
        marker = getattr(self.app, "_mark_user_scroll_intent", None)
        if marker is not None:
            marker()

    def _size_updated(
        self,
        size: Size,
        virtual_size: Size,
        container_size: Size,
        layout: bool = True,
    ) -> bool:
        """Re-apply the history hold when virtual_size changes.

        Photos loading above the viewport grow virtual_size without going
        through _render_messages.  The apply runs synchronously after
        super(): virtual_size and widget virtual_region are current here.
        """
        if (
            size == self._size
            and virtual_size == self.virtual_size
            and container_size == self._container_size
        ):
            return False
        changed = super()._size_updated(size, virtual_size, container_size, layout)
        if changed:
            handler = getattr(self.app, "_on_history_layout_changed", None)
            if handler is not None:
                handler()
        return changed

    def watch_virtual_size(self, old_value: Size, new_value: Size) -> None:
        """Synchronously shift scroll_y when content above the viewport grows.

        Fires when virtual_size is set during layout, before the compositor
        update and paint.  When a history hold is active, growth from
        prepended messages or photos loading above shifts everything down;
        adjusting scroll_y here keeps the held widget at the same screen row
        in the same paint cycle, without waiting for a deferred callback.
        The deferred _apply_history_hold still runs afterwards to fine-tune
        using exact widget positions.
        """
        delta = new_value.height - old_value.height
        if delta == 0:
            return
        handler = getattr(self.app, "_on_history_virtual_size_changed", None)
        if handler is not None:
            handler(delta)

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        if round(old_value) == round(new_value):
            return
        handler = getattr(self.app, "_on_conversation_scroll", None)
        if handler is not None:
            handler(old_value, new_value)


class FixedWidthInput(Input):
    """Single-line input whose per-edit virtual_size update is layout-free.

    Textual's Input assigns ``virtual_size`` on every edit and that reactive
    requests a full screen layout.  A single-line field's width never depends
    on its content, so the layout is pure waste; cursor scrolling inside the
    field is driven by ``scroll_to_region`` and keeps working.
    """

    virtual_size = Reactive(Size(0, 0), layout=False)


class ComposerInput(FixedWidthInput):
    """Single-line composer which enters message selection on Up."""

    async def _on_key(self, event: events.Key) -> None:
        if event.key == "up":
            handler = getattr(self.app, "_handle_composer_up", None)
            if handler is not None and handler(event):
                return
        await super()._on_key(event)


class AttachmentItem(ListItem):
    """One attachment in the keyboard-accessible save picker."""

    def __init__(self, message: Message, position: int) -> None:
        kind = message.attachment_kind or "file"
        text = str(message.text)
        if _is_generated_caption(text, kind):
            text = _kind_label(kind)
        label = Text(f"{position}. {message.sender}: {text}")
        super().__init__(Label(label))
        self.attachment_id = str(message.attachment_id)


class AttachmentPicker(ModalScreen[str | None]):
    """Choose one of the current thread's attachments with the keyboard."""

    CSS = """
    AttachmentPicker { align: center middle; background: #071418 80%; }
    AttachmentPicker #attachment-dialog {
        width: 72; max-width: 100%; height: auto; max-height: 100%;
        padding: 1 1 0 1; background: #0b2227; border: round #28545a;
    }
    AttachmentPicker #attachment-title {
        height: 1; color: #5eead4; text-style: bold;
        overflow: hidden; text-overflow: ellipsis;
    }
    AttachmentPicker #attachment-list {
        height: auto; max-height: 16; margin-top: 1;
        background: #071418; border: round #28545a;
    }
    AttachmentPicker #attachment-list:focus { border: round #5eead4; }
    AttachmentPicker AttachmentItem {
        height: auto; min-height: 1; padding: 0 1;
        background: #0d2026; color: #d7e6e8;
    }
    AttachmentPicker AttachmentItem.-highlight { background: #17494d; color: #ffffff; }
    AttachmentPicker #attachment-help {
        height: 1; margin-top: 1; color: #86aeb2;
        overflow: hidden; text-overflow: ellipsis;
    }
    """

    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]

    def __init__(self, messages: list[Message], title: str) -> None:
        super().__init__()
        self._attachments = [m for m in messages if m.attachment_id]
        self._title = str(title)

    def compose(self) -> ComposeResult:
        with Vertical(id="attachment-dialog"):
            yield Static(
                Text(f"Save attachment | {self._title}", style="bold #5eead4"),
                id="attachment-title", markup=False,
            )
            yield ListView(
                *(AttachmentItem(m, p) for p, m in enumerate(self._attachments, start=1)),
                id="attachment-list",
            )
            yield Static(
                Text("Up/Down choose | Enter select | Esc cancel"),
                id="attachment-help", markup=False,
            )

    def on_mount(self) -> None:
        attachments = self.query_one("#attachment-list", ListView)
        attachments.index = 0 if self._attachments else None
        attachments.focus()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if event.list_view.id != "attachment-list":
            return
        event.stop()
        if isinstance(event.item, AttachmentItem):
            self.dismiss(event.item.attachment_id)

    def action_cancel(self) -> None:
        self.dismiss(None)


class PhotoViewer(ModalScreen[None]):
    """A larger view of a single photo; Esc closes, Left/Right step through
    the photos of the same group when the app provides a step callback."""

    CSS = """
    PhotoViewer { align: center middle; background: #071418 90%; }
    PhotoViewer #photo-container {
        width: auto; height: auto;
        background: #0b2227; border: round #5eead4; padding: 0 1;
    }
    PhotoViewer #photo-hint {
        height: 1; color: #86aeb2; text-align: center; margin-top: 1;
    }
    """

    BINDINGS = [
        Binding("escape", "close", "Close", show=False),
        Binding("q", "close", "Close", show=False),
        Binding("left", "step_left", "Previous photo", show=False),
        Binding("right", "step_right", "Next photo", show=False),
    ]

    def __init__(
        self,
        image: PILImage.Image,
        *,
        position_text: str = "",
        on_step: Callable[[int], Awaitable[tuple[PILImage.Image, str] | None]] | None = None,
    ) -> None:
        super().__init__()
        self._image = image
        self._position_text = position_text
        self._on_step = on_step
        self._stepping = False
        self._image_widget: ImageWidget | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="photo-container"):
            self._image_widget = ImageWidget(self._image, id="photo-full")
            yield self._image_widget
            yield Static(
                Text(self._hint_text(), style="#86aeb2"), id="photo-hint", markup=False
            )

    def _hint_text(self) -> str:
        if self._on_step is not None:
            return f"{self._position_text} | Left/Right | Esc closes"
        if self._position_text:
            return f"{self._position_text} | Esc closes"
        return "Esc closes"

    def on_mount(self) -> None:
        self._fit_photo()

    def on_resize(self) -> None:
        self._fit_photo()

    def _fit_photo(self) -> None:
        """Fit within 70% of the window, never larger than the photo's own pixels."""
        from textual_image._terminal import get_cell_size
        cell = get_cell_size()
        width, height = self._image.size
        scale = min(
            1.0,
            self.size.width * 0.7 * cell.width / width,
            self.size.height * 0.7 * cell.height / height,
        )
        photo = self._image_widget
        if photo is None:
            photo = self.query_one("#photo-full", ImageWidget)
        photo.styles.width = columns = max(1, round(width * scale / cell.width))
        photo.styles.height = max(1, round(height * scale / cell.height))
        self.query_one("#photo-hint").styles.width = max(columns, 10)

    async def action_step_left(self) -> None:
        await self._step(-1)

    async def action_step_right(self) -> None:
        await self._step(1)

    async def _step(self, delta: int) -> None:
        if self._on_step is None or self._stepping:
            return
        self._stepping = True
        try:
            result = await self._on_step(delta)
        finally:
            self._stepping = False
        if result is None:
            return
        image, position_text = result
        self._swap_image(image, position_text)

    def _swap_image(self, image: PILImage.Image, position_text: str) -> None:
        old = self._image_widget
        # No id on the replacement: the original keeps "photo-full" and a
        # duplicate id would be rejected while both are mounted.
        new = ImageWidget(image)
        self._image = image
        self._position_text = position_text
        self._image_widget = new
        if old is not None:
            self.mount(new, before=old)
            _cleanup_image_widget(old)
            old.remove()
        else:
            self.mount(new, before=0)
        self._fit_photo()
        self.query_one("#photo-hint", Static).update(
            Text(self._hint_text(), style="#86aeb2")
        )

    def _free_image(self) -> None:
        _cleanup_image_widget(self._image_widget)

    def action_close(self) -> None:
        self._free_image()
        self.dismiss(None)

    def on_unmount(self) -> None:
        self._free_image()


class MessengerApp(App[None]):
    """A two-pane messenger that explicitly opens chats before reading them."""

    TITLE = "M/TUI"
    SUB_TITLE = "Dark ink messenger"
    AUTO_REFRESH_SECONDS = 3.0
    NARROW_WIDTH = 76
    MALLOC_TRIM_INTERVAL = 3.0

    CSS = """
    Screen { background: #071418; color: #d7e6e8; }
    #panes { height: 1fr; min-height: 0; }
    #inbox-pane {
        width: 36; min-width: 25; max-width: 46; height: 1fr;
        border-right: tall #1d4a4f; background: #09191e;
    }
    #inbox-meta { height: 2; padding: 1 1 0 1; }
    #inbox-heading { width: 1fr; color: #5eead4; text-style: bold; }
    #inbox-count { width: auto; color: #86aeb2; }
    #search {
        margin: 0 1 1 1; background: #0e242a; color: #e6f4f3;
        border: round #28545a;
    }
    #search:focus { border: round #5eead4; background: #103037; }
    #inbox {
        height: 1fr; margin: 0 1 1 1; background: transparent;
        overflow-y: auto;
    }
    #inbox:focus { border: round #2f6f73; }
    ConversationItem {
        height: auto; min-height: 3; margin: 0 0 1 0; padding: 0 1;
        background: #0d2026; color: #d7e6e8; border-left: tall #28545a;
        overflow: hidden; text-wrap: nowrap; text-overflow: ellipsis;
    }
    ConversationItem.-highlight { background: #123a3e; border-left: tall #5eead4; }
    #inbox:focus ConversationItem.-highlight { background: #17494d; color: #ffffff; }
    #chat-pane {
        width: 1fr; height: 1fr; min-width: 0; background: #071418;
    }
    #chat-title {
        height: 2; padding: 1 2 0 2; color: #e6f4f3; text-style: bold;
        overflow: hidden; text-overflow: ellipsis;
    }
    #history-status {
        height: auto; min-height: 0; max-height: 2; padding: 0 2;
        color: #86aeb2; overflow: hidden; text-overflow: ellipsis;
    }
    #history-status.-loading { color: #5eead4; }
    #history-status.-error { color: #fecdd3; }
    #conversation {
        height: 1fr; min-height: 0; margin: 0 1; padding: 1 1;
        background: #0a1b20; color: #d7e6e8; border: round #28545a;
        scrollbar-color: #2f6f73 #0a1b20; scrollbar-size-vertical: 1;
    }
    #conversation:focus { border: round #5eead4; }
    MessageWidget {
        height: auto; width: 1fr; padding: 0 1; margin-bottom: 1;
    }
    MessageWidget.-selected { background: #123a3e; }
    #conversation:focus MessageWidget.-selected { background: #17494d; }
    MessageWidget .reply-quote { height: auto; color: #86aeb2; }
    MessageWidget .message-line { height: auto; width: 1fr; }
    MessageWidget .message-media {
        height: auto; max-height: 16; width: auto; max-width: 100%;
        margin-top: 1;
    }
    MessageWidget .media-hint { height: 1; color: #86aeb2; }
    MessageWidget .reactions { height: 1; color: #86aeb2; }
    MessageWidget .album-indicator { height: 1; color: #527a80; }
    MessageWidget.-album-active { border-left: tall #5eead4; }
    MessageWidget.-tile {
        width: auto; height: auto; padding: 0; border: blank; margin: 0;
        background: transparent;
    }
    MessageWidget.-tile .message-media {
        margin-top: 0;
    }
    MessageWidget.-tile .media-cull-placeholder {
        overflow: hidden; color: #86aeb2;
    }
    MessageWidget.-tile .media-hint {
        height: 1; overflow: hidden; text-overflow: ellipsis;
    }
    MessageWidget.-tile .reactions {
        height: 1; overflow: hidden; text-overflow: ellipsis;
    }
    MessageWidget.-tile-selected {
        border: heavy #5eead4; background: #123a3e;
    }
    #reply-bar {
        display: none; height: auto; max-height: 2; margin: 1 1 0 1;
        padding: 0 1; background: #0b2227; color: #86aeb2; overflow-y: auto;
    }
    #reply-bar.visible { display: block; }
    #composer {
        margin: 1; background: #0e242a; color: #e6f4f3;
        border: round #28545a;
    }
    #composer:focus { border: round #5eead4; background: #103037; }
    #composer:disabled {
        color: #86aeb2; border: round #1d4a4f; background: #0a1b20;
    }
    #status {
        height: auto; min-height: 1; max-height: 3; padding: 0 1;
        background: #0b2227; color: #a9c7ca; overflow-y: auto;
    }
    #status.busy { color: #5eead4; }
    #status.ok { color: #99f6e4; }
    #status.error {
        color: #fecdd3; background: #3b1720; text-style: bold;
    }
    #shortcuts {
        height: auto; min-height: 1; max-height: 3; padding: 0 1;
        background: #071418; color: #6f969b; overflow-y: auto;
    }
    Screen.narrow #inbox-pane {
        width: 100%; min-width: 0; max-width: 100%;
        border-right: none;
    }
    Screen.narrow #chat-pane {
        display: none; width: 100%;
    }
    Screen.narrow.chat-open #inbox-pane {
        display: none;
    }
    Screen.narrow.chat-open #chat-pane {
        display: block;
    }
    Screen.narrow #chat-title {
        padding: 1 1 0 1;
    }
    Screen.narrow #conversation {
        margin: 0;
    }
    Screen.narrow #composer {
        margin: 1 0;
    }
    """

    BINDINGS = [
        Binding("ctrl+q", "quit", "Quit", show=False),
        Binding("ctrl+r", "refresh", "Refresh", show=False),
        Binding("escape", "back", "Back", show=False),
        Binding("/", "search", "Search", show=False),
        Binding("f2", "emoji", "Emoji", show=False),
        Binding("f3", "send_image", "Send image", show=False),
        Binding("f4", "send_file", "Send file", show=False),
        Binding("f5", "save_attachment", "Save attachment", show=False),
    ]

    def __init__(
        self,
        backend: Backend,
        *,
        demo: bool = False,
        inline_audio_output: str | None = None,
    ) -> None:
        super().__init__()
        self.backend = backend
        self.demo = demo
        self._inline_audio_output = (
            inline_audio_output
            if inline_audio_output is not None
            else os.environ.get("M_TUI_INLINE_AUDIO_OUTPUT")
        )
        self.close_error: Exception | None = None

        self._conversations: list[Conversation] = []
        self._visible_conversations: list[Conversation] = []
        self._selected_id: str | None = None
        self._highlighted_id: str | None = None
        self._rendered_thread_id: str | None = None
        self._current_messages: list[Message] = []
        self._window_start = 0
        self._local_page_pending = False
        self._visible_media_entries = []
        self._message_layout = None
        self._message_cursor_id: str | None = None
        self._message_cursor_thread_id: str | None = None
        self._rendered_cursor_id: str | None = None
        self._reply_target: tuple[str, str, ReplyTo] | None = None
        self._drafts: dict[str, str] = {}
        self._pending_composer_values: list[str] = []

        self._backend_lock = asyncio.Lock()
        self._inbox_lock = asyncio.Lock()
        self._conversation_generation = 0
        self._message_generation = 0
        self._send_generation = 0
        self._transfer_generation = 0
        self._modal_generation = 0
        self._started = False
        self._shutting_down = False
        self._close_started = False
        self._sending = False
        self._transferring = False
        self._modal_depth = 0
        self._refreshing = False
        self._loading_messages = False
        self._auto_refresh_running = False
        self._focus_composer_when_idle = False

        self._ui_ready = False
        self._width = 80
        self._status_priority = 0
        self._refresh_timer: Timer | None = None
        self._first_refresh_running = False
        self._gc_dirty_timer: Timer | None = None
        self._decode_slots = asyncio.Semaphore(2)
        self._last_malloc_trim = 0.0
        self._malloc_trim_task: asyncio.Task | None = None
        self._malloc_trim_timer: Timer | None = None
        self._malloc_trim_pending = False
        self._media_decode_box: dict[str, tuple[int, int]] = {}

        self._message_widgets: dict[tuple[str, str, int], MessageWidget] = {}
        self._media_groups: list[MediaGroup] = []

        self._media_ready: dict[str, Path] = {}
        self._media_images: dict[str, PILImage.Image] = {}
        self._media_poster: dict[str, Path] = {}
        self._media_poster_images: dict[str, PILImage.Image] = {}
        self._media_poster_failed: set[str] = set()
        self._media_duration: dict[str, float] = {}
        self._media_detected: dict[str, str] = {}
        self._media_loading: set[str] = set()
        self._media_revalidating: set[str] = set()
        self._media_image_loading: set[str] = set()
        self._media_failed: set[str] = set()
        self._media_errors: dict[str, str] = {}
        self._media_download_attempts: dict[str, int] = {}
        self._media_retry_pending: dict[str, tuple[str, str]] = {}
        self._media_manual_retry: set[str] = set()
        self._media_queue: list[tuple[str, str, str]] = []
        self._media_queue_thread: str | None = None
        self._media_worker_running = False
        self._media_worker_paused = False
        self._media_wanted: set[str] = set()
        self._media_wanted_widgets: set[tuple[str, str, int]] = set()
        self._media_active: set[str] = set()
        self._media_active_widgets: set[tuple[str, str, int]] = set()
        self._media_manual_wanted: set[str] = set()
        self._media_manual_widgets: set[tuple[str, str, int]] = set()
        self._media_viewer_key: str | None = None
        self._media_viewer_widget: tuple[str, str, int] | None = None
        self._media_cull_timer: Timer | None = None
        self._media_cull_max_timer: Timer | None = None
        self._media_wanted_clock = 0
        self._media_last_wanted: dict[str, int] = {}
        self._media_decoded_bytes: dict[str, int] = {}
        self._media_cell_sizes: dict[
            tuple[str, str, str, int], tuple[int, int]
        ] = {}
        self._media_cell_width: int | None = None
        self._media_displayed: set[tuple[str, str, str, int]] = set()
        self._media_decode_workers: dict[str, object] = {}
        self._media_decode_threads: dict[str, str] = {}
        self._media_load_tokens: dict[str, int] = {}
        self._media_load_token_counter = 0
        self._album_cursor: dict[str, int] = {}
        self._kitty_graphics = _kitty_graphics_supported()
        self._inline_player: InlineVideoController | None = None
        self._inline_resume_after_modal = False
        self._inline_resize_generation = 0
        self._inline_pending_resize: tuple | None = None
        self._inline_missing_mpv_notified = False
        self._audio_player: AudioPlayer | None = None
        self._audio_timer: Timer | None = None

        # -- older-message history state -----------------------------------
        self._history_loading: set[str] = set()
        self._history_exhausted: set[str] = set()
        self._history_error: dict[str, str] = {}
        self._history_generation = 0
        # thread_id -> (widget_key, row_offset_within_viewport)
        self._history_hold: dict[str, tuple[tuple[str, str, int], int]] = {}
        self._history_scroll_adjustment = False
        # Infinite-scroll gesture tracking.
        # Monotonic time of the last user wheel/key/scroll input event.
        self._last_user_input_time = 0.0
        # Monotonic time of the last user scroll intent (wheel/key/scrollbar).
        # Scroll changes within ~1 s of this are treated as user-caused.
        self._user_scroll_intent_at = 0.0
        # True after a result that was not "loaded with added > 0"; the next
        # request needs a >0.4 s pause since the last input AND y <= 0.
        self._history_gesture_failed = False
        # True when pin_required arrived while near-top (y > 0); the dialog
        # opens only on a new user request at the actual top (y <= 0).
        self._history_pin_deferred = False
        # Whether the in-flight history request was made at y <= 0.
        self._history_request_at_top = True

    def compose(self) -> ComposeResult:
        inbox_heading = "INBOX (DEMO)" if self.demo else "INBOX"
        yield Horizontal(
            Vertical(
                Horizontal(
                    Static(Text(inbox_heading, style="bold"), id="inbox-heading"),
                    Static(Text("0"), id="inbox-count"),
                    id="inbox-meta",
                ),
                FixedWidthInput(placeholder="Search conversations", id="search"),
                InboxListView(id="inbox"),
                id="inbox-pane",
            ),
            Vertical(
                Static(Text("No conversation open"), id="chat-title"),
                Static(Text(""), id="history-status", markup=False),
                ConversationView(id="conversation"),
                Static(Text(""), id="reply-bar", markup=False),
                ComposerInput(
                    placeholder="Select a conversation to reply",
                    id="composer",
                    disabled=True,
                    select_on_focus=False,
                ),
                id="chat-pane",
            ),
            id="panes",
        )
        yield Static(Text("Starting backend..."), id="status")
        yield Static(Text(""), id="shortcuts")

    async def on_mount(self) -> None:
        self._ui_ready = True
        self._width = self.size.width
        self._render_welcome()
        self._apply_responsive()
        self.query_one("#inbox", ListView).focus()
        gc_tune.install()
        # Paint the UI at once; the first refresh runs in a worker so a slow
        # backend start never delays the first paint.  Polling starts only
        # after that first refresh has finished.
        self._set_status("Connecting...", tone="busy", priority=1, force=True)
        self._first_refresh_running = True
        self.run_worker(
            self._first_refresh(),
            name="m-tui-first-refresh",
            exclusive=False,
            exit_on_error=False,
        )

    async def _first_refresh(self) -> None:
        """First conversation refresh, off the mount path.

        Starts the polling timer only after it finishes, so a poll can never
        run in parallel with or before the first refresh.
        """
        try:
            await self._refresh_conversations(manual=True, connecting=True)
        finally:
            self._first_refresh_running = False
        if not self._shutting_down and self._refresh_timer is None:
            self._refresh_timer = self.set_interval(
                self.AUTO_REFRESH_SECONDS, self._refresh_tick,
            )

    async def on_event(self, event: events.Event) -> None:
        # Every raw input event passes through here before being forwarded;
        # note it so idle-time GC collections never interrupt typing,
        # scrolling or clicks.
        if isinstance(event, (events.InputEvent, events.Paste)):
            gc_tune.note_input()
        await super().on_event(event)

    def _gc_busy(self) -> bool:
        """True while a collection would interrupt active work."""
        player = self._inline_player
        audio = self._audio_player
        return (
            self._modal_depth > 0
            or self._sending
            or self._transferring
            or self._refreshing
            or self._loading_messages
            or self._auto_refresh_running
            or bool(self._history_loading)
            or (player is not None and not player.stopped and not player.paused)
            or (audio is not None and not audio.stopped and not audio.paused)
        )

    def _gc_mark_dirty(self) -> None:
        """Mark the heap dirty and arm the one-shot idle collect timer."""
        if self._shutting_down:
            return
        if gc_tune.mark_dirty():
            self._gc_arm()

    def _gc_note_widget_churn(self, n: int = 1) -> None:
        """Count mounted/removed message widgets; arm the timer at 50+."""
        if self._shutting_down:
            return
        if gc_tune.note_widget_churn(n):
            self._gc_arm()

    def _gc_arm(self) -> None:
        """Arm a one-shot timer for the idle collect; never ticks forever."""
        if self._gc_dirty_timer is None and not self._shutting_down:
            self._gc_dirty_timer = self.set_timer(1.0, self._gc_on_dirty_timer)

    def _gc_on_dirty_timer(self) -> None:
        """One-shot idle collect; a busy or still-active app retries later."""
        self._gc_dirty_timer = None
        if self._shutting_down:
            return
        if gc_tune.maybe_collect(busy=self._gc_busy()):
            return  # collected; the dirty flag is cleared
        if gc_tune.is_dirty():
            self._gc_arm()  # busy or not yet idle; retry later

    async def on_unmount(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        self._ui_ready = False
        gc_tune.restore()
        if self._gc_dirty_timer is not None:
            self._gc_dirty_timer.stop()
            self._gc_dirty_timer = None
        if self._malloc_trim_timer is not None:
            self._malloc_trim_timer.stop()
            self._malloc_trim_timer = None
        if self._malloc_trim_task is not None:
            self._malloc_trim_task.cancel()
            self._malloc_trim_task = None
        self._stop_inline(restore=False)
        self._stop_audio(restore=False)
        self._conversation_generation += 1
        self._message_generation += 1
        self._send_generation += 1
        self._transfer_generation += 1
        self._modal_generation += 1
        if self._refresh_timer is not None:
            self._refresh_timer.stop()
            self._refresh_timer = None
        if self._media_cull_timer is not None:
            self._media_cull_timer.stop()
            self._media_cull_timer = None
        if self._media_cull_max_timer is not None:
            self._media_cull_max_timer.stop()
            self._media_cull_max_timer = None
        for worker in self._media_decode_workers.values():
            worker.cancel()
        self._media_decode_workers.clear()
        async with self._backend_lock:
            if self._close_started:
                return
            self._close_started = True
            try:
                await self.backend.close()
            except Exception as exc:
                self.close_error = exc

    def on_resize(self, event: events.Resize) -> None:
        self._width = event.size.width
        if self._ui_ready:
            self._apply_responsive()
            player = self._inline_player
            if player is not None and not player.stopped:
                self._inline_resize_generation += 1
                generation = self._inline_resize_generation
                self.call_after_refresh(
                    self._restart_inline_after_resize,
                    player,
                    player.position(),
                    generation,
                )
            self._schedule_media_cull()

    def _apply_responsive(self) -> None:
        self.screen.set_class(self._width < self.NARROW_WIDTH, "narrow")
        self.screen.set_class(self._selected_id is not None, "chat-open")
        self._update_shortcuts()

    async def on_key(self, event: events.Key) -> None:
        """App-level keys for when the message area or nothing has focus (F)."""
        if self._shutting_down or self._modal_depth:
            return
        focused = self.focused
        if self._selected_id is None:
            return
        on_message_area = isinstance(focused, ConversationView)
        on_nothing = focused is None
        if not (on_message_area or on_nothing):
            return
        if self._message_cursor_id is not None:
            return
        if event.key == "up":
            event.stop()
            event.prevent_default()
            self._select_latest_message()
            self._mark_user_scroll_intent()
        elif event.key == "down":
            # Down with nothing selected returns to the composer (draft kept).
            event.stop()
            event.prevent_default()
            self._save_draft()
            composer = self.query_one("#composer", Input)
            if not composer.disabled:
                composer.focus()
        elif (
            event.character is not None
            and event.character.isprintable()
            and event.character != "/"
        ):
            event.stop()
            event.prevent_default()
            composer = self.query_one("#composer", Input)
            if not composer.disabled:
                composer.focus()
                composer.insert_text_at_cursor(event.character)

    def _update_shortcuts(self) -> None:
        if not self._ui_ready:
            return
        narrow = self._width < self.NARROW_WIDTH
        actions = "F2 emoji | F3 image | F4 file | F5 save"
        message = self._message_for_cursor()
        if self._message_cursor_id is not None and message is not None:
            media_hint = ""
            if message.attachment_id and not message.unsent:
                kind = message.attachment_kind or "file"
                player = self._inline_player
                if (
                    player is not None
                    and player.matches(
                        str(self._selected_id or ""),
                        str(message.id),
                        self._cache_key_for(message),
                    )
                ):
                    action = "resume" if player.paused else "pause"
                    media_hint = f" | o {action} | Esc stop | f full screen"
                elif kind == "image":
                    media_hint = " | o open"
                elif kind == "video":
                    media_hint = " | o play inline | f full screen"
                else:
                    audio = self._audio_player
                    if (
                        audio is not None
                        and not audio.stopped
                        and audio.matches(
                            str(self._selected_id or ""),
                            str(message.id),
                            self._cache_key_for(message),
                        )
                    ):
                        action = "resume" if audio.paused else "pause"
                        media_hint = f" | o {action} | Esc stop"
                    elif kind == "audio":
                        media_hint = " | o play"
            # Extra navigation hints go on the second line so the first
            # line keeps its old width and never wraps into an extra row
            # (a taller shortcuts bar would squeeze the conversation view).
            extra_hint = ""
            if message.attachment_id:
                entries, units = self._current_layout()
                selected = self._selected_entry(entries, units)
                if selected is not None and len(units[selected[0]]) > 1:
                    extra_hint = "Left/Right photos | "
            audio = self._audio_player
            if (
                audio is not None
                and not audio.stopped
                and audio.matches(
                    str(self._selected_id or ""),
                    str(message.id),
                    self._cache_key_for(message),
                )
            ):
                extra_hint = "Left/Right seek | "
            value = (
                "Up/Down select | c copy | r reply | e react | u unsend (own only)"
                f"{media_hint} | Enter/Esc composer\n"
                f"{extra_hint}Ctrl+r refresh | Ctrl+q quit"
            )
        elif self._reply_target is not None:
            value = (
                f"{actions} | Enter send reply | Esc cancel reply\n"
                "Up select message | Ctrl+r refresh | Ctrl+q quit"
            )
        elif narrow and self._selected_id is not None:
            value = (
                f"{actions}\nEnter send | Up select message | Esc inbox | "
                "Ctrl+r refresh | Ctrl+q quit"
            )
        elif narrow:
            value = (
                f"Enter open | / search | Ctrl+r refresh | Ctrl+q quit\n"
                f"{actions} (open a chat first)"
            )
        elif self._selected_id is not None:
            value = (
                f"{actions} | Enter send | Up select message | Esc back\n"
                "/ search | Ctrl+r refresh | Ctrl+q quit"
            )
        else:
            value = (
                f"Enter open | / search | Ctrl+r refresh | Ctrl+q quit\n"
                f"{actions} (open a chat first)"
            )
        self._update_static_text(self.query_one("#shortcuts", Static), Text(value))

    def _set_status(
        self,
        message: str,
        *,
        tone: str = "info",
        priority: int = 0,
        force: bool = False,
    ) -> None:
        if not self._ui_ready:
            return
        if not force and priority < self._status_priority:
            return
        self._status_priority = priority
        status = self.query_one("#status", Static)
        self._update_static_text(status, Text(message))
        for class_name, enabled in (
            ("busy", tone == "busy"),
            ("ok", tone == "ok"),
            ("error", tone == "error"),
        ):
            if status.has_class(class_name) != enabled:
                status.set_class(enabled, class_name)

    @staticmethod
    def _exception_text(exc: Exception) -> str:
        return str(exc) or exc.__class__.__name__

    async def _ensure_started_locked(self) -> None:
        if not self._started:
            await self.backend.start()
            self._started = True

    def _filtered_conversations(self) -> list[Conversation]:
        query = self.query_one("#search", Input).value.strip().casefold()
        if not query:
            return list(self._conversations)
        return [
            c for c in self._conversations
            if query in " ".join((str(c.id), str(c.title), str(c.preview))).casefold()
        ]

    @staticmethod
    def _update_static_text(
        widget: Static, text: Text, *, layout: bool = True, force: bool = False
    ) -> None:
        """Update a Static only when its plain text or styling actually changed."""
        old = widget.content
        if not force and isinstance(old, Text):
            if (
                old.plain == text.plain
                and old.spans == text.spans
                and old.style == text.style
            ):
                return
        elif not force and str(old) == text.plain and not text.spans and not text.style:
            return
        widget.update(text, layout=layout)

    def _inbox_anchor(self, inbox: ListView) -> tuple[str | None, int]:
        """Return the top visible conversation and its row within the viewport."""
        scroll_y = inbox.scroll_offset.y
        if scroll_y <= 0:
            return None, 0
        for item in inbox.children:
            if not isinstance(item, ConversationItem):
                continue
            region = item.virtual_region
            if region.bottom > scroll_y:
                return item.conversation_id, region.y - scroll_y
        return None, 0

    async def _rebuild_inbox(self) -> None:
        if not self._ui_ready or self._shutting_down:
            return
        inbox = self.query_one("#inbox", InboxListView)
        async with self._inbox_lock:
            if not self._ui_ready or self._shutting_down:
                return
            filtered = self._filtered_conversations()
            desired_ids = [str(conversation.id) for conversation in filtered]
            old_items = list(inbox.children)
            if all(isinstance(item, ConversationItem) for item in old_items):
                old_rows = list(old_items)
            else:
                old_rows = []
            old_ids = [item.conversation_id for item in old_rows]
            previous_id = self._selected_id or self._highlighted_id
            expected_index = next(
                (p for p, conversation_id in enumerate(desired_ids) if conversation_id == previous_id),
                None,
            )
            if expected_index is None and filtered:
                expected_index = 0
            expected_highlight = (
                desired_ids[expected_index] if expected_index is not None else None
            )
            highlight_ok = (
                inbox.index == expected_index
                and self._highlighted_id == expected_highlight
                and [item.conversation_id for item in old_rows if item.highlighted]
                == ([expected_highlight] if expected_highlight is not None else [])
            )
            if (
                len(old_rows) == len(old_items) == len(filtered)
                and old_ids == desired_ids
                and highlight_ok
                and all(
                    item.title_text == str(conversation.title)
                    and item.preview_text == preview_text(str(conversation.preview))
                    for item, conversation in zip(old_rows, filtered)
                )
            ):
                self._visible_conversations = filtered
                self._update_static_text(
                    self.query_one("#inbox-count", Static),
                    Text(f"{len(filtered)}/{len(self._conversations)}"),
                    layout=False,
                )
                return

            had_focus = inbox.has_focus
            scroll_offset = inbox.scroll_offset
            anchor_id, anchor_offset = self._inbox_anchor(inbox)
            order_changed = old_ids != desired_ids or len(old_rows) != len(old_items)
            old_by_id = {item.conversation_id: item for item in old_rows}
            reusable = (
                bool(old_rows)
                and len(old_by_id) == len(old_rows)
                and len(set(desired_ids)) == len(desired_ids)
                and any(conversation_id in old_by_id for conversation_id in desired_ids)
            )

            inbox._highlight_suspensions += 1
            try:
                if not reusable:
                    if old_items:
                        await inbox.remove_children(old_items)
                    current = [ConversationItem(conversation) for conversation in filtered]
                    if current:
                        await inbox.extend(current)
                else:
                    current = list(old_rows)
                    for position, conversation in enumerate(filtered):
                        conversation_id = str(conversation.id)
                        if (
                            position < len(current)
                            and current[position].conversation_id == conversation_id
                        ):
                            item = current[position]
                        else:
                            item = old_by_id.get(conversation_id)
                            if item is not None:
                                old_position = current.index(item)
                                inbox.move_child(item, before=current[position])
                                current.pop(old_position)
                                current.insert(position, item)
                            else:
                                item = ConversationItem(conversation)
                                if position < len(current):
                                    await inbox.mount(item, before=current[position])
                                else:
                                    await inbox.mount(item)
                                current.insert(position, item)
                        item.update_conversation(conversation)
                    removals = current[len(filtered):]
                    if removals:
                        await inbox.remove_children(removals)
                    current = current[:len(filtered)]

                self._visible_conversations = filtered
                index = expected_index
                inbox.index = index
                self._highlighted_id = (
                    str(filtered[index].id) if index is not None else None
                )
                for position, item in enumerate(current):
                    highlighted = position == index
                    if item.highlighted != highlighted:
                        item.highlighted = highlighted
            finally:
                inbox._highlight_suspensions -= 1

            self._update_static_text(
                self.query_one("#inbox-count", Static),
                Text(f"{len(filtered)}/{len(self._conversations)}"),
                layout=False,
            )
            if had_focus and self.focused is None:
                inbox.focus()
            if order_changed and (anchor_id is not None or scroll_offset.y > 0):
                self.call_after_refresh(
                    self._restore_inbox_scroll,
                    inbox,
                    scroll_offset,
                    anchor_id,
                    anchor_offset,
                )

    def _restore_inbox_scroll(
        self,
        inbox: ListView,
        offset: Offset,
        anchor_id: str | None = None,
        anchor_offset: int = 0,
    ) -> None:
        if self._shutting_down or not self._ui_ready:
            return
        y = offset.y
        if anchor_id is not None:
            anchor = next(
                (
                    item
                    for item in inbox.children
                    if isinstance(item, ConversationItem)
                    and item.conversation_id == anchor_id
                ),
                None,
            )
            if anchor is not None:
                y = anchor.virtual_region.y - anchor_offset
        y = min(max(0, y), max(0, inbox.max_scroll_y))
        if y != inbox.scroll_offset.y or offset.x != inbox.scroll_offset.x:
            inbox.scroll_to(
                x=offset.x, y=y, animate=False, immediate=True, release_anchor=False
            )

    def _save_draft(self) -> None:
        if not self._ui_ready or self._selected_id is None:
            return
        value = self.query_one("#composer", Input).value
        if value:
            self._drafts[self._selected_id] = value
        else:
            self._drafts.pop(self._selected_id, None)

    def _set_composer_value(self, value: str) -> None:
        composer = self.query_one("#composer", Input)
        if composer.value == value:
            return
        self._pending_composer_values.append(value)
        composer.value = value

    def _update_reply_bar(self) -> None:
        if not self._ui_ready:
            return
        bar = self.query_one("#reply-bar", Static)
        target = self._reply_target
        if target is None:
            bar.set_class(False, "visible")
            self._update_static_text(bar, Text(""))
        else:
            _, _, reply_to = target
            bar.set_class(True, "visible")
            self._update_static_text(
                bar, Text(f"Replying to {reply_to.sender}: {reply_to.text}")
            )
        self._update_shortcuts()

    def _clear_reply_target(self) -> None:
        self._reply_target = None
        self._update_reply_bar()

    def _clear_message_selection(self) -> None:
        self._message_cursor_id = None
        self._message_cursor_thread_id = None

    def _selectable_message_ids(self) -> list[str]:
        return list(dict.fromkeys(m.id for m in self._current_messages if m.id))

    def _message_for_cursor(self) -> Message | None:
        if (
            self._selected_id is None
            or self._message_cursor_id is None
            or self._message_cursor_thread_id != self._selected_id
        ):
            return None
        for message in self._current_messages:
            if message.id == self._message_cursor_id:
                return message
        return None

    def _selection_owns_scroll(self) -> bool:
        """True while message-selection mode owns the scroll position.

        While a message or tile is selected, automatic scroll-to-end (from
        culling passes or re-renders) must not move the view: it would undo
        the explicit selection scroll and cut the selected tile off.
        """
        return (
            self._selected_id is not None
            and self._message_cursor_id is not None
            and self._message_cursor_thread_id == self._selected_id
        )

    # -- media helpers -----------------------------------------------------

    def _cache_key_for(self, message: Message) -> str:
        return media_cache_key(str(self._selected_id or ""), str(message.attachment_id))

    @staticmethod
    def _media_item_key(
        cache_key: str, widget_key: tuple[str, str, int]
    ) -> tuple[str, str, str, int]:
        """Identify one media region, including its album occurrence."""
        return (cache_key, widget_key[0], widget_key[1], widget_key[2])

    def _media_widget_wanted(
        self, widget_key: tuple[str, str, int], cache_key: str
    ) -> bool:
        if widget_key in self._media_active_widgets:
            return True
        if widget_key in self._media_manual_widgets:
            return True
        if widget_key == self._media_viewer_widget:
            return True
        player = self._inline_player
        if (
            player is not None
            and not player.stopped
            and player.thread_id == self._selected_id
            and player.cache_key == cache_key
            and player.message_widget.widget_key == widget_key
        ):
            return True
        audio = self._audio_player
        return bool(
            audio is not None
            and not audio.stopped
            and audio.thread_id == self._selected_id
            and audio.cache_key == cache_key
            and audio.widget_key == widget_key
        )

    def _media_key_wanted(self, cache_key: str) -> bool:
        """True when this key may start work in the current layout pass."""
        if cache_key in self._media_active or cache_key in self._media_manual_wanted:
            return True
        if cache_key == self._media_viewer_key:
            return True
        player = self._inline_player
        if (
            player is not None
            and not player.stopped
            and player.thread_id == self._selected_id
            and player.cache_key == cache_key
        ):
            return True
        audio = self._audio_player
        return bool(
            audio is not None
            and not audio.stopped
            and audio.thread_id == self._selected_id
            and audio.cache_key == cache_key
        )

    def _media_protected_keys(self) -> set[str]:
        keys = self._media_wanted | self._media_manual_wanted
        if self._media_viewer_key is not None:
            keys.add(self._media_viewer_key)
        player = self._inline_player
        if (
            player is not None
            and not player.stopped
            and player.thread_id == self._selected_id
        ):
            keys.add(player.cache_key)
        audio = self._audio_player
        if (
            audio is not None
            and not audio.stopped
            and audio.thread_id == self._selected_id
        ):
            keys.add(audio.cache_key)
        return keys

    def _schedule_media_cull(self) -> None:
        """Trailing 100 ms debounce with a 300 ms max wait.

        The trailing edge means the final scroll position always wins, but
        during a long continuous scroll the trailing timer never fires.
        The max-wait timer guarantees work starts at most 300 ms after the
        first unserved request, so photos load while scrolling.
        """
        if not self._ui_ready or self._shutting_down:
            return
        if self._media_cull_timer is not None:
            self._media_cull_timer.stop()
        else:
            # First call in a burst: arm the max-wait timer.
            if self._media_cull_max_timer is not None:
                self._media_cull_max_timer.stop()
            self._media_cull_max_timer = self.set_timer(
                0.3, self._media_cull_max_fired
            )
        self._media_cull_timer = self.set_timer(0.1, self._media_cull_timer_fired)

    def _media_cull_timer_fired(self) -> None:
        self._media_cull_timer = None
        if self._media_cull_max_timer is not None:
            self._media_cull_max_timer.stop()
            self._media_cull_max_timer = None
        self._recompute_media_wanted()

    def _media_cull_max_fired(self) -> None:
        """Max-wait fired: run the pass even if the trailing timer is pending."""
        self._media_cull_max_timer = None
        if self._media_cull_timer is not None:
            self._media_cull_timer.stop()
            self._media_cull_timer = None
        self._recompute_media_wanted()

    def _reset_media_culling(self, previous_thread: str | None) -> None:
        if self._media_cull_timer is not None:
            self._media_cull_timer.stop()
            self._media_cull_timer = None
        if self._media_cull_max_timer is not None:
            self._media_cull_max_timer.stop()
            self._media_cull_max_timer = None
        self._media_wanted.clear()
        self._media_wanted_widgets.clear()
        self._media_active.clear()
        self._media_active_widgets.clear()
        self._media_manual_wanted.clear()
        self._media_manual_widgets.clear()
        self._media_viewer_key = None
        self._media_viewer_widget = None
        if previous_thread is None:
            return
        for cache_key, thread_id in list(self._media_decode_threads.items()):
            if thread_id != previous_thread:
                continue
            self._media_load_tokens.pop(cache_key, None)
            self._media_image_loading.discard(cache_key)
            self._media_decode_threads.pop(cache_key, None)
            worker = self._media_decode_workers.pop(cache_key, None)
            if worker is not None:
                worker.cancel()

    def _remember_media_cell_sizes(self) -> None:
        thread_id = self._selected_id
        if thread_id is None or self._rendered_thread_id != thread_id:
            return
        view = self.query_one("#conversation", ConversationView)
        width = view.content_region.width or view.size.width
        if width > 0 and self._media_cell_width not in {None, width}:
            # Cell sizes from the old geometry must not pin the new layout.
            self._media_cell_sizes.clear()
            for widget in self._message_widgets.values():
                widget._media_cell_size = None
                if widget._image_widget is not None and not isinstance(
                    widget.parent, MediaGroup
                ):
                    # Tiles are re-boxed by their group on the next apply.
                    widget._image_widget.styles.width = "auto"
                    widget._image_widget.styles.height = "auto"
        if width > 0:
            self._media_cell_width = width
        for widget_key, widget in self._message_widgets.items():
            image = widget._image_widget
            if not widget.message.attachment_id or image is None:
                continue
            size = image.content_region.size
            if size.width <= 0 or size.height <= 0:
                size = image.outer_size
            if size.width <= 0 or size.height <= 0:
                continue
            cache_key = media_cache_key(thread_id, str(widget.message.attachment_id))
            item_key = self._media_item_key(cache_key, widget_key)
            cell_size = (size.width, size.height)
            self._media_cell_sizes[item_key] = cell_size
            self._media_displayed.add(item_key)
            widget._media_cell_size = cell_size

    def _media_display_for_widget(
        self, message: Message, widget_key: tuple[str, str, int]
    ) -> tuple[str | None, object | None, str, tuple[int, int] | None]:
        if not message.attachment_id or message.unsent:
            return None, None, "", None
        media_text, media_image, media_kind = self._media_display_for(
            message, widget_key=widget_key
        )
        cache_key = media_cache_key(
            str(self._selected_id or ""), str(message.attachment_id)
        )
        item_key = self._media_item_key(cache_key, widget_key)
        return media_text, media_image, media_kind, self._media_cell_sizes.get(item_key)

    def _update_media_widget(self, widget: MessageWidget) -> None:
        thread_id = self._selected_id
        if thread_id is None or self._rendered_thread_id != thread_id:
            return
        parent = widget.parent
        if isinstance(parent, MediaGroup):
            # Tiles are laid out by their group; re-apply the whole group so
            # box sizes stay consistent across its tiles.
            self._reapply_group(parent)
            return
        media_text, media_image, media_kind, cell_size = (
            self._media_display_for_widget(widget.message, widget.widget_key)
        )
        if media_image is None:
            _cleanup_image_widget(widget._image_widget)
        widget.update(
            widget.message,
            selected=widget._selected,
            album_index=widget._album_index,
            album_size=widget._album_size,
            media_text=media_text,
            media_image=media_image,
            media_kind=media_kind,
            media_cell_size=cell_size,
        )

    def _refresh_media_item(self, thread_id: str, cache_key: str) -> None:
        """Repaint only rows for one attachment, never the whole message list."""
        if (
            self._shutting_down
            or self._selected_id != thread_id
            or self._rendered_thread_id != thread_id
        ):
            return
        seen_groups: set[int] = set()
        for widget in list(self._message_widgets.values()):
            attachment_id = str(widget.message.attachment_id)
            if attachment_id and media_cache_key(thread_id, attachment_id) == cache_key:
                parent = widget.parent
                if isinstance(parent, MediaGroup):
                    if id(parent) in seen_groups:
                        continue
                    seen_groups.add(id(parent))
                self._update_media_widget(widget)
        self._schedule_media_cull()

    def _recompute_media_wanted(self) -> None:
        thread_id = self._selected_id
        if (
            not self._ui_ready
            or self._shutting_down
            or thread_id is None
            or self._rendered_thread_id != thread_id
        ):
            return
        view = self.query_one("#conversation", ConversationView)
        viewport_height = (
            view.scrollable_content_region.height
            or view.content_region.height
            or view.size.height
        )
        if viewport_height <= 0:
            return
        widgets = list(self._message_widgets.values())
        if widgets and view.virtual_size.height <= 0:
            # A freshly opened chat has no trustworthy geometry yet. Layout
            # notifications will schedule another pass; do not enqueue all.
            return
        self._remember_media_cell_sizes()
        scroll_y = view.scroll_offset.y
        viewport_bottom = scroll_y + viewport_height

        # Inline playback survives partial overlap and popup modals, but a
        # completely off-screen player is stopped and restored to its poster.
        player = self._inline_player
        if player is not None and not player.stopped and not self._modal_depth:
            region = player.widget.region
            viewport = view.scrollable_content_region
            partly_visible = (
                region.width <= 0
                or region.height <= 0
                or (
                    region.right > viewport.x
                    and region.x < viewport.right
                    and region.bottom > viewport.y
                    and region.y < viewport.bottom
                )
            )
            if not partly_visible:
                self._stop_inline(restore=True, release_manual=True)

        # A completely off-screen audio player is stopped and reaped too.
        # Content coordinates are used: compositor regions are unreliable
        # for widgets far outside the viewport.
        audio = self._audio_player
        if audio is not None and not audio.stopped and not self._modal_depth:
            audio_widget = self._message_widgets.get(audio.widget_key)
            if audio_widget is not None:
                region = self._view_region(audio_widget)
                partly_visible = (
                    region.bottom > scroll_y and region.y < viewport_bottom
                )
                if not partly_visible:
                    self._stop_audio()

        extended_top = scroll_y - 1.5 * viewport_height
        extended_bottom = scroll_y + 2.5 * viewport_height
        wanted_entries: list[
            tuple[int, float, float, int, Message, str, tuple[str, str, int]]
        ] = []
        for index, (message, widget_key, _, _) in enumerate(self._visible_media_entries):
            if not message.attachment_id or message.unsent:
                continue
            if (message.attachment_kind or "file") not in {"image", "video", "audio"}:
                continue
            widget = self._message_widgets.get(widget_key)
            if widget is None:
                continue
            region = self._view_region(widget)
            if region.height <= 0:
                continue
            if region.y >= extended_bottom or region.bottom <= extended_top:
                continue
            if region.y < viewport_bottom and region.bottom > scroll_y:
                distance = 0.0
            elif region.bottom <= scroll_y:
                distance = float(scroll_y - region.bottom)
            else:
                distance = float(region.y - viewport_bottom)
            center_distance = abs(
                region.y + region.height / 2 - (scroll_y + viewport_height / 2)
            )
            cache_key = media_cache_key(thread_id, str(message.attachment_id))
            wanted_entries.append(
                (
                    0 if distance == 0 else 1,
                    distance,
                    center_distance,
                    index,
                    message,
                    cache_key,
                    widget_key,
                )
            )
        wanted_entries.sort(key=lambda item: item[:4])
        active_entries = wanted_entries[:_MEDIA_WORK_WINDOW]
        old_active_widgets = set(self._media_active_widgets)
        self._media_wanted = {item[5] for item in wanted_entries}
        self._media_wanted_widgets = {item[6] for item in wanted_entries}
        self._media_active = {item[5] for item in active_entries}
        self._media_active_widgets = {item[6] for item in active_entries}
        self._media_wanted_clock += 1
        for cache_key in self._media_protected_keys():
            self._media_last_wanted[cache_key] = self._media_wanted_clock

        # Queued but not-started work leaves with the wanted set. Remaining
        # entries are reprioritized visible-first, then by distance.
        self._media_queue[:] = [
            entry for entry in self._media_queue
            if entry[0] == thread_id and self._media_key_wanted(entry[2])
        ]
        priority: dict[str, int] = {}
        for index, item in enumerate(active_entries):
            priority.setdefault(item[5], index)
        self._media_queue.sort(key=lambda entry: priority.get(entry[2], len(priority)))

        affected_widgets = (
            old_active_widgets
            | self._media_active_widgets
            | self._media_manual_widgets
        )
        if self._media_viewer_widget is not None:
            affected_widgets.add(self._media_viewer_widget)
        view_height = view.content_region.height or viewport_height
        # Exact bottom test: after the user scrolls up even one notch, the
        # view must not be re-pinned.  A 2-row tolerance would match one
        # wheel notch and snap the view back to the end.
        was_at_bottom = not self._selection_owns_scroll() and (
            view.is_pinned
            or scroll_y >= view.max_scroll_y
        )
        if not was_at_bottom:
            for widget_key in affected_widgets:
                widget = self._message_widgets.get(widget_key)
                if widget is not None and widget.virtual_region.bottom <= scroll_y:
                    self._capture_history_hold(thread_id)
                    break

        # Start work in priority order before updating any rows. Mounting is
        # still decided per widget region, independently for album items.
        for (
            _visible,
            _distance,
            _center,
            _index,
            message,
            _cache_key,
            widget_key,
        ) in active_entries:
            self._media_display_for(message, widget_key=widget_key)
        self._media_queue.sort(key=lambda entry: priority.get(entry[2], len(priority)))
        for widget_key, widget in list(self._message_widgets.items()):
            if widget_key in affected_widgets:
                self._update_media_widget(widget)
        self._evict_decoded_images()
        if was_at_bottom:
            self.call_after_refresh(self._scroll_to_end, thread_id)
        elif thread_id in self._history_hold:
            self.call_after_refresh(self._apply_history_hold, thread_id)
        self.call_after_refresh(self._remember_media_cell_sizes)

    def _media_display_for(
        self,
        message: Message,
        *,
        widget_key: tuple[str, str, int] | None = None,
    ) -> tuple[str | None, object | None, str]:
        """Return (hint_text, PIL_image_or_None, kind) for a message.

        All loading side effects are gated by the current wanted set. Disk
        cache hits never require an RPC, and image decode happens off-thread.
        """
        if not message.attachment_id or message.unsent:
            return None, None, ""
        kind = message.attachment_kind or "file"
        cache_key = self._cache_key_for(message)
        player = self._inline_player
        if (
            player is not None
            and not player.stopped
            and player.matches(str(self._selected_id or ""), str(message.id), cache_key)
            and (
                widget_key is None
                or player.message_widget.widget_key == widget_key
            )
        ):
            return (
                player.hint_text,
                self._media_poster_images.get(cache_key),
                "video",
            )

        if kind == "audio":
            return self._audio_display_for(message, cache_key, widget_key)
        if kind in {"file", ""} or kind not in {"image", "video"}:
            name = caption_attachment_name(str(message.text))
            return (
                file_row_text(
                    name,
                    size_bytes=message.attachment_size,
                    width=self._media_row_width(),
                ),
                None,
                "file",
            )
        if cache_key in self._media_retry_pending:
            label = "photo" if kind == "image" else "video"
            return f"Loading {label}...", None, kind
        if cache_key in self._media_failed:
            label = "Photo" if kind == "image" else "Video"
            reason = self._media_errors.get(cache_key, "")
            detail = f": {reason}" if reason else ""
            return f"{label} failed to load{detail}. Press o to retry.", None, kind

        wanted = self._media_key_wanted(cache_key)
        show_image = (
            wanted
            if widget_key is None
            else self._media_widget_wanted(widget_key, cache_key)
        )
        if cache_key not in self._media_ready and wanted:
            self._try_load_from_disk_cache(message, cache_key, kind)
        if cache_key in self._media_revalidating:
            label = "photo" if kind == "image" else "video"
            return f"Loading {label}...", None, kind
        if cache_key in self._media_ready:
            detected = self._media_detected.get(cache_key, kind)
            is_video = detected in {"gif", "video"} or kind == "video"
            if is_video:
                duration = self._media_duration.get(cache_key)
                label = "GIF" if detected == "gif" else "video"
                if duration is not None and duration > 0:
                    hint = f"\u25b6 {label} {format_duration(duration)}, press o to play"
                else:
                    hint = f"\u25b6 {label}, press o to play"
                poster_img = self._media_poster_images.get(cache_key) if show_image else None
                if poster_img is not None and self._media_stored_too_small(cache_key):
                    # The shown size grew past this decode; decode again.
                    self._media_poster_images.pop(cache_key, None)
                    self._media_decoded_bytes.pop(cache_key, None)
                    self._media_decode_box.pop(cache_key, None)
                    poster_img = None
                if (
                    wanted
                    and self._media_poster_images.get(cache_key) is None
                    and cache_key not in self._media_poster_failed
                    and cache_key not in self._media_image_loading
                ):
                    self._load_media_image_off_thread(
                        cache_key,
                        thread_id=str(self._selected_id or ""),
                        attachment_id=str(message.attachment_id),
                    )
                return hint, poster_img, "video"
            img = self._media_images.get(cache_key) if show_image else None
            if img is not None and self._media_stored_too_small(cache_key):
                # The shown size grew past this decode; decode again larger.
                self._media_images.pop(cache_key, None)
                self._media_decoded_bytes.pop(cache_key, None)
                self._media_decode_box.pop(cache_key, None)
                img = None
            if img is not None:
                return None, img, "image"
            if (
                wanted
                and self._media_images.get(cache_key) is None
                and cache_key not in self._media_image_loading
            ):
                self._load_media_image_off_thread(
                    cache_key,
                    thread_id=str(self._selected_id or ""),
                    attachment_id=str(message.attachment_id),
                )
            return "Loading photo...", None, "image"
        if cache_key in self._media_loading:
            label = "photo" if kind == "image" else "video"
            return f"Loading {label}...", None, kind
        if self._eligible_for_auto_download(message):
            if wanted:
                self._enqueue_media_download(message)
            label = "photo" if kind == "image" else "video"
            return f"Loading {label}...", None, kind
        label = "Photo" if kind == "image" else "Video"
        return f"{label} not downloaded. Press o to fetch.", None, kind

    def _media_row_width(self) -> int:
        """Column budget for one-line attachment rows (audio/file)."""
        try:
            view = self.query_one("#conversation", ConversationView)
            width = view.content_region.width or view.size.width
        except Exception:
            width = self._width
        return max(16, width - 4)

    def _audio_display_for(
        self,
        message: Message,
        cache_key: str,
        widget_key: tuple[str, str, int] | None,
    ) -> tuple[str | None, object | None, str]:
        """Row text for an audio attachment: player row or load state."""
        thread_id = str(self._selected_id or "")
        player = self._audio_player
        if (
            player is not None
            and not player.stopped
            and player.matches(thread_id, str(message.id), cache_key)
            and (widget_key is None or player.widget_key == widget_key)
        ):
            state = "paused" if player.paused else "playing"
            return (
                audio_row_text(
                    player.label,
                    duration=player.duration,
                    position=player.position(),
                    state=state,
                    width=self._media_row_width(),
                ),
                None,
                "audio",
            )
        if cache_key in self._media_retry_pending or cache_key in self._media_loading:
            return "Loading audio...", None, "audio"
        if cache_key in self._media_failed:
            reason = self._media_errors.get(cache_key, "")
            detail = f": {reason}" if reason else ""
            return f"Audio failed to load{detail}. Press o to retry.", None, "audio"
        wanted = (
            self._media_key_wanted(cache_key)
            if widget_key is None
            else self._media_widget_wanted(widget_key, cache_key)
        )
        if cache_key not in self._media_ready and wanted:
            self._try_load_from_disk_cache(message, cache_key, "audio")
        if cache_key in self._media_revalidating:
            return "Loading audio...", None, "audio"
        if cache_key not in self._media_ready:
            if self._eligible_for_auto_download(message):
                if wanted:
                    self._enqueue_media_download(message)
                return "Loading audio...", None, "audio"
            return "Audio not downloaded. Press o to fetch.", None, "audio"
        duration = self._media_duration.get(cache_key, 0.0)
        label = audio_label(caption_attachment_name(str(message.text)))
        return (
            audio_row_text(
                label,
                duration=duration,
                position=0.0,
                state="idle",
                width=self._media_row_width(),
            ),
            None,
            "audio",
        )

    def _try_load_from_disk_cache(self, message: Message, cache_key: str, kind: str) -> None:
        """Reuse an existing cache file without any RPC, only when wanted."""
        thread_id = self._selected_id
        if thread_id is None or not self._media_key_wanted(cache_key):
            return
        path = media_cache_path(thread_id, str(message.attachment_id))
        if not path.exists():
            return
        try:
            path.touch()
        except OSError:
            pass
        self._media_ready[cache_key] = path
        self._media_revalidating.add(cache_key)
        self.run_worker(
            self._revalidate_cached_media(thread_id, str(message.attachment_id), cache_key, path),
            name="m-tui-media-revalidate",
            exclusive=False,
            exit_on_error=False,
        )

    async def _revalidate_cached_media(self, thread_id: str, attachment_id: str, cache_key: str, path: Path) -> None:
        """Revalidate a disk-cached file off-thread."""
        try:
            data = await run_off_ui(lambda: path.read_bytes())
            detected = await run_off_ui(detect_media_kind, data)
            self._media_detected[cache_key] = detected
            message = next(
                (
                    item
                    for item in self._current_messages
                    if str(item.attachment_id) == attachment_id and not item.unsent
                ),
                None,
            )
            message_kind = (message.attachment_kind or "") if message is not None else ""
            if (
                detected in {"gif", "video"}
                and thread_id == self._selected_id
                and self._media_key_wanted(cache_key)
                and ffmpeg_available()
            ):
                try:
                    duration = await run_off_ui(probe_video_duration, path)
                    self._media_duration[cache_key] = duration
                    poster = poster_cache_path(thread_id, attachment_id)
                    if not poster.exists():
                        await run_off_ui(extract_poster_frame, path, poster)
                    self._media_poster[cache_key] = poster
                    poster.touch()
                except MediaError:
                    pass
            elif (
                (detected == "audio" or message_kind == "audio")
                and thread_id == self._selected_id
                and self._media_key_wanted(cache_key)
                and ffmpeg_available()
            ):
                try:
                    self._media_duration[cache_key] = await run_off_ui(
                        probe_video_duration, path
                    )
                except MediaError:
                    pass
            if detected in {"image", "gif", "video"} or message_kind in {"image", "video"}:
                self._load_media_image_off_thread(
                    cache_key, thread_id=thread_id, attachment_id=attachment_id
                )
            self._refresh_media_item(thread_id, cache_key)
        except Exception:
            self._media_failed.add(cache_key)
            self._media_ready.pop(cache_key, None)
            self._refresh_media_item(thread_id, cache_key)
        finally:
            self._media_revalidating.discard(cache_key)

    def _load_media_image_off_thread(
        self,
        cache_key: str,
        *,
        thread_id: str | None = None,
        attachment_id: str | None = None,
    ) -> None:
        """Decode one wanted display image or poster off the UI thread."""
        path = self._media_ready.get(cache_key)
        thread_id = thread_id or self._selected_id
        if (
            path is None
            or thread_id is None
            or thread_id != self._selected_id
            or not self._media_key_wanted(cache_key)
            or cache_key in self._media_image_loading
            or self._shutting_down
        ):
            return
        self._media_image_loading.add(cache_key)
        self._media_decode_threads[cache_key] = thread_id
        self._media_load_token_counter += 1
        token = self._media_load_token_counter
        self._media_load_tokens[cache_key] = token
        worker = self.run_worker(
            self._do_load_media_image(
                cache_key,
                path,
                thread_id=thread_id,
                attachment_id=attachment_id,
                token=token,
            ),
            name="m-tui-media-image",
            exclusive=False,
            exit_on_error=False,
        )
        self._media_decode_workers[cache_key] = worker

    @staticmethod
    def _decoded_image_size(image: PILImage.Image) -> int:
        return image.width * image.height * len(image.getbands())

    def _store_decoded_image(
        self, cache_key: str, image: PILImage.Image, *, poster: bool
    ) -> None:
        if poster:
            self._media_images.pop(cache_key, None)
            self._media_poster_images[cache_key] = image
            self._media_poster_failed.discard(cache_key)
        else:
            self._media_poster_images.pop(cache_key, None)
            self._media_images[cache_key] = image
        self._media_decoded_bytes[cache_key] = self._decoded_image_size(image)

    def _evict_decoded_images_lru(self, keep_key: str | None = None) -> None:
        """Compatibility name for the shared wanted-aware byte budget."""
        self._evict_decoded_images()

    def _evict_decoded_images(self) -> None:
        """Evict non-wanted decodes, least recently wanted first.

        Photos and posters share one 96 MiB budget. If wanted items alone
        exceed it they are all retained rather than causing an evict/reload
        loop. Disk files remain cached and are never removed here.
        """
        keys = list(dict.fromkeys([*self._media_images, *self._media_poster_images]))
        total = 0
        for cache_key in keys:
            image = self._media_images.get(cache_key) or self._media_poster_images.get(cache_key)
            if image is None:
                continue
            size = self._media_decoded_bytes.get(cache_key)
            if size is None:
                size = self._decoded_image_size(image)
                self._media_decoded_bytes[cache_key] = size
            total += size
        if total <= MAX_DECODED_IMAGE_BYTES:
            return
        protected = self._media_protected_keys()
        candidates = sorted(
            (key for key in keys if key not in protected),
            key=lambda key: (self._media_last_wanted.get(key, 0), key),
        )
        victims: list[str] = []
        for cache_key in candidates:
            if total <= MAX_DECODED_IMAGE_BYTES:
                break
            size = self._media_decoded_bytes.get(cache_key, 0)
            self._media_images.pop(cache_key, None)
            self._media_poster_images.pop(cache_key, None)
            self._media_decoded_bytes.pop(cache_key, None)
            total -= size
            victims.append(cache_key)
        thread_id = self._selected_id
        if thread_id is not None:
            for cache_key in victims:
                self._refresh_media_item(thread_id, cache_key)
        if victims:
            self._schedule_malloc_trim()

    def _schedule_malloc_trim(self) -> None:
        """Return freed photo memory to the OS, off the UI thread.

        Rate-limited to one trim per MALLOC_TRIM_INTERVAL seconds; evictions
        that arrive inside the window set a pending flag and arm one trailing
        trim, so the last eviction of a burst is never lost.  Silently
        skipped on non-glibc platforms (see media.malloc_trim).
        """
        if self._shutting_down:
            return
        self._malloc_trim_pending = True
        self._pump_malloc_trim()

    def _pump_malloc_trim(self) -> None:
        if self._shutting_down or not self._malloc_trim_pending:
            return
        task = self._malloc_trim_task
        if task is not None and not task.done():
            return  # a trim is in flight; its done callback re-pumps
        wait = self.MALLOC_TRIM_INTERVAL - (time.monotonic() - self._last_malloc_trim)
        if wait > 0:
            if self._malloc_trim_timer is None:
                self._malloc_trim_timer = self.set_timer(wait, self._on_malloc_trim_timer)
            return
        self._malloc_trim_pending = False
        self._last_malloc_trim = time.monotonic()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        # Keep a reference: a bare create_task result can be collected.
        task = loop.create_task(run_off_ui(malloc_trim))
        self._malloc_trim_task = task
        task.add_done_callback(lambda _t: self._pump_malloc_trim())

    def _on_malloc_trim_timer(self) -> None:
        self._malloc_trim_timer = None
        self._pump_malloc_trim()

    def _media_needed_px(self, cache_key: str) -> tuple[int, int] | None:
        """Pixel box to decode this attachment at: the largest cell box it is
        shown in, times the real cell pixel size, plus headroom.

        Capped at the inline maximum.  Returns None when no cell box is
        known yet (first layout pending); callers then use the inline
        maximum, which is always >= any later needed box.
        """
        boxes = [
            size for key, size in self._media_cell_sizes.items()
            if key[0] == cache_key
        ]
        if not boxes:
            return None
        from textual_image._terminal import get_cell_size

        cell = get_cell_size()
        cells_w = max(b[0] for b in boxes)
        cells_h = max(b[1] for b in boxes)
        width = max(1, round(cells_w * max(1, cell.width) * INLINE_IMAGE_HEADROOM))
        height = max(1, round(cells_h * max(1, cell.height) * INLINE_IMAGE_HEADROOM))
        cap = inline_image_max_px()
        return min(width, cap[0]), min(height, cap[1])

    def _media_stored_too_small(self, cache_key: str) -> bool:
        """True when the stored decode is smaller than its new shown size.

        Fires when the terminal or the shown cell box grew after the decode;
        the caller drops the stored image so it is decoded again.
        """
        box = self._media_decode_box.get(cache_key)
        needed = self._media_needed_px(cache_key)
        if box is None or needed is None:
            return False
        return needed[0] > box[0] or needed[1] > box[1]

    async def _decode_display_image(
        self, path: Path, cache_key: str
    ) -> tuple[PILImage.Image, tuple[int, int]]:
        """Decode one display image off-thread near its shown size.

        At most two decodes run at once; the rest wait their turn (visible
        photos are enqueued first by _recompute_media_wanted).  Returns the
        image and the pixel box it was decoded for, so a later growth of
        the shown size can trigger a re-decode.
        """
        target = self._media_needed_px(cache_key)
        box = target if target is not None else inline_image_max_px()
        async with self._decode_slots:
            if target is not None:
                img = await run_off_ui(
                    load_display_image, path, target[0], target[1]
                )
            else:
                img = await run_off_ui(load_display_image, path)
        return img, box

    async def _do_load_media_image(
        self,
        cache_key: str,
        path: Path,
        *,
        thread_id: str | None = None,
        attachment_id: str | None = None,
        token: int | None = None,
    ) -> None:
        """Decode an image, or obtain and decode a video/GIF poster."""
        thread_id = thread_id or self._selected_id
        detected = self._media_detected.get(cache_key, "image")

        def current() -> bool:
            return bool(
                token is None
                or (
                    self._media_load_tokens.get(cache_key) == token
                    and thread_id == self._selected_id
                    and not self._shutting_down
                )
            )

        try:
            if detected in {"gif", "video"}:
                if not current() or not self._media_key_wanted(cache_key):
                    return
                poster_path = self._media_poster.get(cache_key)
                if poster_path is None and thread_id is not None and attachment_id is not None:
                    if self._media_duration.get(cache_key) is None and ffmpeg_available():
                        try:
                            self._media_duration[cache_key] = await run_off_ui(
                                probe_video_duration, path
                            )
                        except MediaError:
                            pass
                    poster_path = poster_cache_path(thread_id, attachment_id)
                    if not poster_path.exists():
                        await run_off_ui(extract_poster_frame, path, poster_path)
                    self._media_poster[cache_key] = poster_path
                if poster_path is not None and poster_path.exists():
                    try:
                        poster_img, box = await self._decode_display_image(
                            poster_path, cache_key
                        )
                        if current():
                            self._media_decode_box[cache_key] = box
                            self._store_decoded_image(cache_key, poster_img, poster=True)
                            self._evict_decoded_images()
                    except Exception:
                        if current():
                            self._media_poster_failed.add(cache_key)
            else:
                img, box = await self._decode_display_image(path, cache_key)
                if current():
                    self._media_decode_box[cache_key] = box
                    self._store_decoded_image(cache_key, img, poster=False)
                    self._evict_decoded_images()
        except Exception as exc:
            if current():
                if detected in {"gif", "video"}:
                    self._media_poster_failed.add(cache_key)
                else:
                    self._media_failed.add(cache_key)
                    self._media_errors[cache_key] = self._exception_text(exc)
        finally:
            if token is None or self._media_load_tokens.get(cache_key) == token:
                self._media_load_tokens.pop(cache_key, None)
                self._media_image_loading.discard(cache_key)
                self._media_decode_threads.pop(cache_key, None)
                self._media_decode_workers.pop(cache_key, None)
                if thread_id is not None:
                    self._refresh_media_item(thread_id, cache_key)

    def _load_poster_image_off_thread(self, cache_key: str) -> None:
        """Compatibility wrapper; posters use the same decode path/budget."""
        thread_id = self._media_decode_threads.get(cache_key) or self._selected_id
        attachment_id = next(
            (
                str(message.attachment_id)
                for message in self._current_messages
                if message.attachment_id
                and media_cache_key(str(thread_id or ""), str(message.attachment_id)) == cache_key
            ),
            None,
        )
        self._load_media_image_off_thread(
            cache_key, thread_id=thread_id, attachment_id=attachment_id
        )

    async def _do_load_poster_image(self, cache_key: str, poster_path: Path) -> None:
        """Direct poster decode retained for callers of the old helper."""
        thread_id = self._selected_id
        try:
            img = await run_off_ui(load_display_image, poster_path)
            self._store_decoded_image(cache_key, img, poster=True)
            self._evict_decoded_images()
        except Exception:
            self._media_poster_failed.add(cache_key)
        finally:
            self._media_image_loading.discard(cache_key)
            if thread_id is not None:
                self._refresh_media_item(thread_id, cache_key)

    def _eligible_for_auto_download(self, message: Message) -> bool:
        if not message.attachment_id or message.unsent:
            return False
        kind = message.attachment_kind or "file"
        if kind not in {"image", "video", "audio"}:
            return False
        size = message.attachment_size
        if size and size > MAX_AUTO_DOWNLOAD_BYTES:
            return False
        return True

    def _enqueue_media_download(self, message: Message) -> None:
        thread_id = self._selected_id
        if thread_id is None or not message.attachment_id:
            return
        cache_key = self._cache_key_for(message)
        if not self._media_key_wanted(cache_key):
            return
        if (
            cache_key in self._media_ready
            or cache_key in self._media_loading
            or cache_key in self._media_failed
        ):
            return
        if self._media_queue_thread != thread_id:
            self._media_queue.clear()
            self._media_queue_thread = thread_id
        entry = (thread_id, str(message.attachment_id), cache_key)
        if entry not in self._media_queue:
            self._media_queue.append(entry)
        if not self._media_worker_running:
            self._media_worker_running = True
            self.run_worker(
                self._run_media_queue(),
                name="m-tui-media-queue",
                exclusive=False,
                exit_on_error=False,
            )

    async def _run_media_queue(self) -> None:
        """Process the media download queue one item at a time.

        keeps entries when a modal is open and resumes after;
        (6c) cleans up stale .downloading files; (6d) keeps bytes in cache
        but does not touch another chat's UI; (6e) no file reads on the UI
        thread.
        """
        try:
            while self._media_queue and not self._shutting_down:
                # If a modal is open, pause and keep entries.
                if self._modal_depth:
                    self._media_worker_paused = True
                    return
                self._media_worker_paused = False
                thread_id, attachment_id, cache_key = self._media_queue.pop(0)
                if self._shutting_down:
                    break
                if thread_id != self._selected_id:
                    continue
                if not self._media_key_wanted(cache_key):
                    continue
                if cache_key in self._media_ready:
                    continue
                message = next(
                    (
                        item for item in self._current_messages
                        if str(item.attachment_id) == attachment_id and not item.unsent
                    ),
                    None,
                )
                if message is not None and media_cache_path(thread_id, attachment_id).exists():
                    self._try_load_from_disk_cache(message, cache_key, "image")
                    continue
                self._media_loading.add(cache_key)
                self._refresh_media_item(thread_id, cache_key)
                error: Exception | None = None
                try:
                    async with self._backend_lock:
                        if (
                            self._shutting_down
                            or thread_id != self._selected_id
                            or not self._media_key_wanted(cache_key)
                        ):
                            continue
                        await self._ensure_started_locked()
                        self._media_download_attempts[cache_key] = (
                            self._media_download_attempts.get(cache_key, 0) + 1
                        )
                        target = media_cache_path(thread_id, attachment_id)
                        tmp = target.with_suffix(".downloading")
                        # Remove stale .downloading from a crash.
                        tmp.unlink(missing_ok=True)
                        await self.backend.download(thread_id, attachment_id, str(tmp))
                    # Read bytes off the UI thread.
                    data = await run_off_ui(lambda: tmp.read_bytes())
                    await run_off_ui(lambda: tmp.unlink(missing_ok=True))
                    # Check the message wasn't unsent during the download.
                    # If it was, discard the result entirely.
                    if thread_id == self._selected_id:
                        msg_still_valid = any(
                            m.attachment_id == attachment_id and not m.unsent
                            for m in self._current_messages
                        )
                        if not msg_still_valid:
                            # Message was unsent or removed during download.
                            continue
                    detected = await run_off_ui(detect_media_kind, data)
                    stored = await run_off_ui(store_in_cache, thread_id, attachment_id, data)
                    # Keep bytes in cache even if chat changed.
                    self._media_detected[cache_key] = detected
                    self._media_ready[cache_key] = stored
                    self._media_errors.pop(cache_key, None)
                    self._media_download_attempts.pop(cache_key, None)
                    self._media_retry_pending.pop(cache_key, None)
                    self._media_manual_retry.discard(cache_key)
                    if (
                        detected in {"gif", "video"}
                        and thread_id == self._selected_id
                        and self._media_key_wanted(cache_key)
                        and ffmpeg_available()
                    ):
                        try:
                            duration = await run_off_ui(probe_video_duration, stored)
                            self._media_duration[cache_key] = duration
                            poster = poster_cache_path(thread_id, attachment_id)
                            await run_off_ui(extract_poster_frame, stored, poster)
                            self._media_poster[cache_key] = poster
                        except Exception:
                            # Poster/duration are nice-to-have; a failure
                            # here must never mark the download as failed.
                            pass
                    elif (
                        (detected == "audio" or (message is not None and (message.attachment_kind or "") == "audio"))
                        and thread_id == self._selected_id
                        and self._media_key_wanted(cache_key)
                        and ffmpeg_available()
                    ):
                        # Voice message: probe the duration only, never a poster.
                        try:
                            self._media_duration[cache_key] = await run_off_ui(
                                probe_video_duration, stored
                            )
                        except Exception:
                            pass
                    # Load only current, wanted media; old-chat results stay
                    # on disk without decoding or repainting the new chat.
                    # Audio and document files are never image-decoded.
                    message_kind = (
                        (message.attachment_kind or "") if message is not None else ""
                    )
                    if detected in {"image", "gif", "video"} or message_kind in {
                        "image",
                        "video",
                    }:
                        self._load_media_image_off_thread(
                            cache_key,
                            thread_id=thread_id,
                            attachment_id=attachment_id,
                        )
                except Exception as exc:
                    error = exc
                finally:
                    self._media_loading.discard(cache_key)
                if self._shutting_down:
                    break
                # Only touch UI if still on the same chat.
                if thread_id != self._selected_id:
                    continue
                if error is not None and cache_key not in self._media_ready:
                    reason = self._exception_text(error)
                    self._media_errors[cache_key] = reason
                    attempts = self._media_download_attempts.get(cache_key, 0)
                    if (
                        _is_unknown_attachment_error(error)
                        and attempts < _MAX_MEDIA_DOWNLOAD_ATTEMPTS
                    ):
                        self._media_retry_pending[cache_key] = (
                            thread_id,
                            attachment_id,
                        )
                        self._media_failed.discard(cache_key)
                    else:
                        self._media_retry_pending.pop(cache_key, None)
                        self._media_failed.add(cache_key)
                    if cache_key in self._media_manual_retry:
                        self._set_status(
                            f"Media download failed: {reason}",
                            tone="error",
                            priority=2,
                            force=True,
                        )
                        self._media_manual_retry.discard(cache_key)
                self._refresh_media_item(thread_id, cache_key)
        finally:
            self._media_worker_running = False
            # Resume if entries remain and no modal is open.
            if self._media_queue and not self._shutting_down and not self._modal_depth:
                self._media_worker_running = True
                self.run_worker(
                    self._run_media_queue(),
                    name="m-tui-media-queue",
                    exclusive=False,
                    exit_on_error=False,
                )

    def _resume_media_queue(self) -> None:
        """Fix 6a: called when a modal closes to resume a paused queue."""
        if (
            self._media_queue
            and not self._media_worker_running
            and not self._shutting_down
            and not self._modal_depth
        ):
            self._media_worker_running = True
            self.run_worker(
                self._run_media_queue(),
                name="m-tui-media-queue",
                exclusive=False,
                exit_on_error=False,
            )

    def _retry_pending_media_after_refresh(
        self,
        thread_id: str,
        messages: list[Message],
    ) -> None:
        """Requeue unknown attachments only after a later message refresh."""
        for cache_key, (pending_thread, attachment_id) in list(
            self._media_retry_pending.items()
        ):
            if pending_thread != thread_id:
                continue
            message = next(
                (
                    item
                    for item in messages
                    if str(item.attachment_id) == attachment_id and not item.unsent
                ),
                None,
            )
            if message is None:
                self._media_retry_pending.pop(cache_key, None)
                self._media_download_attempts.pop(cache_key, None)
                self._media_errors.pop(cache_key, None)
                self._media_manual_retry.discard(cache_key)
                continue
            self._enqueue_media_download(message)

    def _retry_media_download(self, message: Message) -> None:
        thread_id = self._selected_id
        if thread_id is None or not message.attachment_id:
            return
        cache_key = self._cache_key_for(message)
        self._media_manual_wanted.add(cache_key)
        self._media_poster_failed.discard(cache_key)
        widget = self._message_widget_for(message)
        if widget is not None:
            self._media_manual_widgets.add(widget.widget_key)
        if (
            cache_key in self._media_failed
            or cache_key in self._media_retry_pending
        ):
            self._media_download_attempts[cache_key] = 0
        self._media_manual_retry.add(cache_key)
        self._media_errors.pop(cache_key, None)
        self._media_retry_pending.pop(cache_key, None)
        self._media_failed.discard(cache_key)
        if cache_key not in self._media_ready:
            self._try_load_from_disk_cache(
                message, cache_key, message.attachment_kind or "file"
            )
        if cache_key not in self._media_ready:
            self._enqueue_media_download(message)
        self._refresh_media_item(thread_id, cache_key)
        self._schedule_media_cull()

    def _invalidate_media_for_unsent(self, thread_id: str, message: Message) -> None:
        """delete cached media using the PREVIOUS attachment ids."""
        if not message.attachment_id:
            return
        cache_key = media_cache_key(thread_id, str(message.attachment_id))
        player = self._inline_player
        if (
            player is not None
            and player.thread_id == thread_id
            and player.cache_key == cache_key
        ):
            self._stop_inline()
        audio = self._audio_player
        if (
            audio is not None
            and audio.thread_id == thread_id
            and audio.cache_key == cache_key
        ):
            self._stop_audio(restore=False)
        delete_cached_media(thread_id, str(message.attachment_id))
        self._media_ready.pop(cache_key, None)
        self._media_images.pop(cache_key, None)
        self._media_poster.pop(cache_key, None)
        self._media_poster_images.pop(cache_key, None)
        self._media_poster_failed.discard(cache_key)
        self._media_duration.pop(cache_key, None)
        self._media_detected.pop(cache_key, None)
        self._media_failed.discard(cache_key)
        self._media_errors.pop(cache_key, None)
        self._media_download_attempts.pop(cache_key, None)
        self._media_retry_pending.pop(cache_key, None)
        self._media_manual_retry.discard(cache_key)
        self._media_loading.discard(cache_key)
        self._media_image_loading.discard(cache_key)
        self._media_queue[:] = [
            entry for entry in self._media_queue if entry[2] != cache_key
        ]
        self._media_wanted.discard(cache_key)
        self._media_active.discard(cache_key)
        self._media_manual_wanted.discard(cache_key)
        self._media_decoded_bytes.pop(cache_key, None)
        self._media_decode_box.pop(cache_key, None)
        self._media_last_wanted.pop(cache_key, None)
        for item_key in list(self._media_cell_sizes):
            if item_key[0] == cache_key:
                self._media_cell_sizes.pop(item_key, None)
        self._media_displayed = {
            item_key for item_key in self._media_displayed
            if item_key[0] != cache_key
        }
        for widget_key in list(
            self._media_wanted_widgets
            | self._media_active_widgets
            | self._media_manual_widgets
        ):
            if widget_key[:2] == (str(message.id), str(message.attachment_id)):
                self._media_wanted_widgets.discard(widget_key)
                self._media_active_widgets.discard(widget_key)
                self._media_manual_widgets.discard(widget_key)
        self._media_load_tokens.pop(cache_key, None)
        worker = self._media_decode_workers.pop(cache_key, None)
        if worker is not None:
            worker.cancel()
        self._media_decode_threads.pop(cache_key, None)

    # -- message rendering -------------------------------------------------

    def _refresh_message_render(self, *, force: bool = False) -> None:
        thread_id = self._selected_id
        if thread_id is not None and self._rendered_thread_id == thread_id:
            self._render_messages(
                thread_id, self._current_messages,
                preserve_scroll=True, force=force,
            )
        self._update_shortcuts()

    def _handle_composer_up(self, event: events.Key) -> bool:
        if (
            event.key != "up"
            or self._shutting_down
            or self._modal_depth
            or self._sending
            or self._transferring
            or self._selected_id is None
            or self._rendered_thread_id != self._selected_id
            or self._loading_messages
        ):
            return False
        event.stop()
        event.prevent_default()
        self._select_latest_message()
        return True

    def _select_latest_message(self) -> None:
        """when scrolled up, select the lowest visible message;
        otherwise select the newest."""
        entries, units = self._current_layout()
        nav_units = self._nav_units(entries, units)
        if self._selected_id is None or not nav_units:
            self._set_status(
                "No messages with stable IDs are available to select.",
                tone="busy", priority=1, force=True,
            )
            return
        self._save_draft()
        view = self.query_one("#conversation", ConversationView)
        # Use content_region height; scrollable_content_region can be 0 in
        # headless/test environments before layout settles.
        view_height = view.content_region.height or view.size.height or 24
        scroll_y = view.scroll_offset.y
        # Check if the user has scrolled up from the bottom.  Exact test:
        # a 2-row tolerance would match one wheel notch.
        at_bottom = (
            view.is_pinned or scroll_y >= view.max_scroll_y
        )
        if at_bottom:
            target_entry = nav_units[-1][0]
        else:
            # Find the lowest visible unit.
            target_entry = nav_units[-1][0]  # fallback
            best_y = -1
            for unit in nav_units:
                for entry_index in unit:
                    widget = self._message_widgets.get(entries[entry_index][1])
                    if widget is None:
                        continue
                    widget_y = self._view_region(widget).y
                    if scroll_y <= widget_y < scroll_y + view_height:
                        if widget_y > best_y:
                            best_y = widget_y
                            target_entry = entry_index
                    break
        self._release_history_hold()
        target = entries[target_entry]
        self._message_cursor_thread_id = self._selected_id
        self._message_cursor_id = str(target[0].id)
        self._album_cursor[str(target[0].id)] = target[2]
        view.focus()
        self._refresh_message_render(force=True)
        self._scroll_to_message(str(target[0].id))
        self._set_status(
            "Message selected. Up/Down move; r replies; e reacts; u unsends own; Esc keeps the draft.",
            priority=1, force=True,
        )

    def _scroll_to_message(self, message_id: str) -> None:
        """Scroll the selected tile (or first part) into view.

        The target is computed from ``_view_region`` (content coordinates)
        rather than ``widget.scroll_visible``: tiles live inside a
        MediaGroup, whose parent-relative ``virtual_region`` makes
        scroll_visible land one row off.  Any history hold is released so
        culling cannot undo the selection scroll.
        """
        view = self.query_one("#conversation", ConversationView)
        view.release_anchor()
        self._release_history_hold()
        entries, units = self._current_layout()
        selected = self._selected_entry(entries, units)
        widget = None
        if selected is not None:
            widget = self._message_widgets.get(entries[selected[1]][1])
        if widget is None:
            # Fallback: first widget with this message id.
            for (key_id, _aid, _occ), candidate in self._message_widgets.items():
                if key_id == message_id:
                    widget = candidate
                    break
        if widget is not None:
            self.call_after_refresh(self._scroll_widget_into_view, widget)

    def _scroll_widget_into_view(self, widget) -> None:
        """Scroll ``widget`` fully into view using content coordinates.

        A tile in the first row of a group also brings the group's sender
        line into view when the union fits the viewport.  An item taller
        than the view aligns to its top.
        """
        if self._shutting_down or self._modal_depth:
            return
        view = self.query_one("#conversation", ConversationView)
        region = self._view_region(widget)
        viewport = view.scrollable_content_region.height
        if viewport <= 0:
            viewport = view.content_region.height or view.size.height or 24
        scroll_y = view.scroll_offset.y
        # Already fully visible: leave the view alone (no surprise scroll).
        if scroll_y <= region.y and region.bottom <= scroll_y + viewport:
            return
        # A tile in the first row of a group also brings the group's sender
        # line into view when the union fits the viewport.
        group = widget.parent
        if isinstance(group, MediaGroup) and getattr(widget, "_mg_role", "") == "tile":
            tiles = [t for t in group.tiles.values() if t.is_attached]
            if tiles:
                first_row_y = min(self._view_region(t).y for t in tiles)
                if region.y <= first_row_y:
                    top = self._view_region(group).y
                    if region.bottom - top <= viewport:
                        region = Region(
                            region.x, top, region.width, region.bottom - top
                        )
        if region.height >= viewport:
            target = region.y
        elif region.bottom > scroll_y + viewport:
            target = region.bottom - viewport
        elif region.y < scroll_y:
            target = region.y
        else:
            return
        target = min(max(0, target), max(0, view.max_scroll_y))
        if target == scroll_y:
            return
        # Not flagged as a history adjustment: the caller (_scroll_to_message)
        # already released any hold, so this explicit selection scroll stands.
        view.scroll_to(
            y=target, animate=False, immediate=True,
            release_anchor=False, force=True,
        )

    def _move_message_selection(self, delta: int) -> None:
        """Move to the previous/next message or group, skipping other tiles.

        Entering a group from above selects its first tile; from below its
        last tile.
        """
        entries, units = self._current_layout()
        nav_units = self._nav_units(entries, units)
        selected = self._selected_entry(entries, units)
        if selected is None:
            return
        unit_index, entry_index = selected
        # Find the nav index whose unit contains the selected entry.
        current_nav = None
        for nav_index, nav_unit in enumerate(nav_units):
            if entry_index in nav_unit:
                current_nav = nav_index
                break
        if current_nav is None:
            return
        new_nav = current_nav + delta
        if new_nav >= len(nav_units):
            self._exit_message_selection()
            return
        if new_nav < 0:
            # Up at the oldest message: check near-top, then record input.
            self._maybe_load_history_near_top()
            self._mark_user_scroll_intent()
            return
        target_unit = nav_units[new_nav]
        # Moving down enters the target from above (first tile); moving up
        # enters it from below (last tile).
        target_entry = target_unit[0] if delta > 0 else target_unit[-1]
        target = entries[target_entry]
        # Selecting a different message releases the history hold.
        self._release_history_hold()
        self._message_cursor_id = str(target[0].id)
        self._album_cursor[str(target[0].id)] = target[2]
        self._refresh_message_render(force=True)
        self._scroll_to_message(self._message_cursor_id)

    def _move_album_selection(self, delta: int) -> None:
        """Move between tiles of the selected group, stopping at the ends."""
        if self._message_cursor_id is None:
            return
        entries, units = self._current_layout()
        selected = self._selected_entry(entries, units)
        if selected is None:
            return
        unit_index, entry_index = selected
        unit = units[unit_index]
        if len(unit) < 2:
            return
        position = unit.index(entry_index)
        new_position = position + delta
        if new_position < 0 or new_position >= len(unit):
            return
        target = entries[unit[new_position]]
        self._message_cursor_id = str(target[0].id)
        self._album_cursor[str(target[0].id)] = target[2]
        self._refresh_message_render(force=True)
        self._scroll_to_message(self._message_cursor_id)

    def _exit_message_selection(self) -> None:
        thread_id = self._selected_id
        self._clear_message_selection()
        self._refresh_message_render()
        if thread_id is not None and not self._sending and not self._transferring:
            self.query_one("#composer", Input).focus()
        self._set_status("Composer focused; draft preserved.", priority=1, force=True)

    def _handle_message_click(
        self, widget_key: tuple[str, str, int], album_index: int | None = None
    ) -> None:
        """clicking a message selects it; clicking a tile also selects
        that tile (its own message id for separate-message groups)."""
        if self._shutting_down or self._modal_depth:
            return
        if self._selected_id is None:
            return
        message_id, _attachment_id, occurrence = widget_key
        if message_id not in self._selectable_message_ids():
            return
        self._save_draft()
        self._release_history_hold()
        self._message_cursor_thread_id = self._selected_id
        self._message_cursor_id = message_id
        # Set the active album part to the clicked one.
        self._album_cursor[message_id] = (
            album_index if album_index is not None else occurrence
        )
        self.query_one("#conversation", ConversationView).focus()
        self._refresh_message_render(force=True)

    async def _handle_message_log_key(self, event: events.Key) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or not self.query_one("#conversation", ConversationView).has_focus
        ):
            return
        view = self.query_one("#conversation", ConversationView)
        # PageUp/Home/ctrl+up are user upward movement.  Mark intent so the
        # resulting scroll (via _on_conversation_scroll) is treated as
        # user-caused.  When already at the top the key produces no scroll
        # event, so check near-top directly for that case only; otherwise
        # the scroll event handles it (avoids double-triggering).
        if event.key in {"pageup", "home", "ctrl+up"}:
            if view.scroll_offset.y <= 0:
                self._maybe_load_history_near_top()
            self._mark_user_scroll_intent()
        if self._message_cursor_id is None:
            if event.key == "up":
                event.stop()
                event.prevent_default()
                # Up with nothing selected enters message selection; the
                # resulting scroll (if any) is checked for near-top by
                # _on_conversation_scroll.  In an empty chat there is
                # nothing to select, so check directly.
                if not self._current_messages:
                    self._maybe_load_history_near_top()
                    self._mark_user_scroll_intent()
                else:
                    self._mark_user_scroll_intent()
                    self._select_latest_message()
            elif event.key == "down":
                # Down with nothing selected returns to the composer.
                event.stop()
                event.prevent_default()
                self._save_draft()
                composer = self.query_one("#composer", Input)
                if not composer.disabled:
                    composer.focus()
            return
        if event.key in {"up", "down"}:
            event.stop()
            event.prevent_default()
            self._move_message_selection(-1 if event.key == "up" else 1)
            self._mark_user_scroll_intent()
        elif event.key in {"left", "right"}:
            event.stop()
            event.prevent_default()
            # Left/Right seeks a playing/paused audio message; otherwise it
            # moves between parts of a selected album.
            audio = self._audio_player
            cursor_message = self._message_for_cursor()
            if (
                audio is not None
                and not audio.stopped
                and cursor_message is not None
                and audio.matches(
                    str(self._selected_id or ""),
                    str(cursor_message.id),
                    self._cache_key_for(cursor_message),
                )
            ):
                delta = -5.0 if event.key == "left" else 5.0
                current = audio.position()
                target = max(0.0, current + delta)
                if audio.duration > 0:
                    target = min(target, audio.duration)
                audio.seek(target - current)
                self._refresh_audio_row()
            else:
                self._move_album_selection(-1 if event.key == "left" else 1)
        elif event.key == "escape":
            event.stop()
            event.prevent_default()
            if self._audio_player is not None:
                # The first Esc stops only playback and preserves selection.
                self._stop_audio()
            elif self._inline_player is not None:
                # The first Esc stops only playback and preserves selection.
                self._stop_inline()
            else:
                self._exit_message_selection()
        elif event.key == "enter":
            event.stop()
            event.prevent_default()
            self._exit_message_selection()
        elif event.key == "f":
            event.stop()
            event.prevent_default()
            await self._open_selected_fullscreen()
        elif event.key == "c" and (message := self._message_for_cursor()) is not None and not message.unsent:
            self.copy_to_clipboard(self.screen.get_selected_text() or message.text)
            self._set_status("Copied.", tone="ok", priority=2, force=True)
        elif event.key == "r":
            event.stop()
            event.prevent_default()
            await self._begin_reply()
        elif event.key == "e":
            event.stop()
            event.prevent_default()
            await self._begin_reaction()
        elif event.key == "u":
            event.stop()
            event.prevent_default()
            await self._begin_unsend()
        elif event.key == "o":
            event.stop()
            event.prevent_default()
            await self._open_selected_media()

    async def _open_selected_media(self) -> None:
        """'o' opens the selected tile (or message); photos open the popup,
        videos play inline.  The popup steps through the group's photos."""
        captured = self._action_message("open")
        if captured is None:
            return
        thread_id, message_id, message = captured
        if not message.attachment_id:
            self._set_status(
                "The selected message has no attachment.",
                tone="busy", priority=1, force=True,
            )
            return
        kind = message.attachment_kind or "file"

        if kind == "audio":
            await self._toggle_audio(thread_id, message)
            return
        if kind in {"file", ""}:
            self._set_status("Press F5 to save this file.", priority=1, force=True)
            return

        # Resolve the selected tile: for groups this is the tile's own
        # message, so every action hits exactly that photo.
        entries, units = self._current_layout()
        selected = self._selected_entry(entries, units)
        unit = units[selected[0]] if selected is not None else None
        if selected is not None:
            message = entries[selected[1]][0]
            message_id = str(message.id)
        else:
            # Fallback: the active album part of the cursor message.
            active_idx = self._album_cursor.get(message_id, 0)
            album_parts = [m for m in self._current_messages if str(m.id) == message_id]
            if album_parts and active_idx < len(album_parts):
                message = album_parts[active_idx]

        cache_key = self._cache_key_for(message)
        self._media_manual_wanted.add(cache_key)
        self._media_poster_failed.discard(cache_key)
        selected_widget = self._message_widget_for(message)
        if selected_widget is not None:
            self._media_manual_widgets.add(selected_widget.widget_key)

        if cache_key in self._media_failed:
            self._retry_media_download(message)
            self._set_status("Retrying download...", tone="busy", priority=1, force=True)
            return

        if cache_key not in self._media_ready:
            self._retry_media_download(message)
            self._set_status("Downloading...", tone="busy", priority=1, force=True)
            return

        if cache_key in self._media_revalidating:
            # A disk cache hit is visible before its asynchronous type probe
            # finishes.  Wait without blocking the UI rather than mistaking a
            # cached GIF for a still photo or a one-shot video.
            self._set_status("Detecting media type...", tone="busy", priority=1, force=True)
            try:
                async with asyncio.timeout(10):
                    while cache_key in self._media_revalidating:
                        await asyncio.sleep(0.05)
            except TimeoutError:
                self._set_status(
                    "Media type detection timed out. Press o to retry.",
                    tone="error", priority=2, force=True,
                )
                return
            if (
                self._shutting_down
                or self._selected_id != thread_id
                or self._message_cursor_id != message_id
            ):
                return
            current = next(
                (
                    item
                    for item in self._current_messages
                    if str(item.id) == str(message.id)
                    and str(item.attachment_id) == str(message.attachment_id)
                    and not item.unsent
                ),
                None,
            )
            if current is None or cache_key not in self._media_ready:
                return
            message = current

        path = self._media_ready[cache_key]
        detected = self._media_detected.get(cache_key, kind)

        if detected == "image" and kind == "image":
            # Load a larger, viewer-sized decode off-thread from the cache
            # file — do NOT reuse the inline thumbnail.
            self._set_status("Loading full-size photo...", tone="busy", priority=1, force=True)
            try:
                from .media import VIEWER_IMAGE_MAX_PX
                viewer_img = await run_off_ui(
                    load_display_image,
                    path,
                    VIEWER_IMAGE_MAX_PX[0],
                    VIEWER_IMAGE_MAX_PX[1],
                    draft=False,
                )
            except MediaError:
                self._set_status(
                    "Photo failed to load. Press o to retry.",
                    tone="error", priority=2, force=True,
                )
                return
            self._media_viewer_key = cache_key
            if selected_widget is not None:
                self._media_viewer_widget = selected_widget.widget_key
            position_text = ""
            on_step = None
            if selected is not None and unit is not None and len(unit) >= 2:
                photos: list[tuple[int, Message, str]] = []
                for i in unit:
                    item = entries[i][0]
                    if not item.attachment_id or item.unsent:
                        continue
                    item_kind = item.attachment_kind or "file"
                    if item_kind != "image":
                        continue
                    item_key = media_cache_key(thread_id, str(item.attachment_id))
                    if self._media_detected.get(item_key, item_kind) != "image":
                        continue  # skip GIFs and videos
                    photos.append((i, item, item_key))
                photo_pos = next(
                    (p for p, (i, _m, _k) in enumerate(photos) if i == selected[1]),
                    None,
                )
                if photo_pos is not None and len(photos) > 1:
                    position_text = f"{photo_pos + 1}/{len(photos)}"
                    on_step = self._make_viewer_step(
                        thread_id, entries, photos, photo_pos
                    )
            await self._push_modal(
                PhotoViewer(viewer_img, position_text=position_text, on_step=on_step),
                thread_id,
                lambda _r: self._photo_viewer_closed(thread_id, message_id),
            )
        elif detected in {"gif", "video"} or kind == "video":
            await self._play_video(
                thread_id, message_id, path, detected == "gif", message=message
            )
        else:
            self._set_status("Press F5 to save this attachment.", priority=1, force=True)

    def _make_viewer_step(
        self,
        thread_id: str,
        entries: list[tuple[Message, tuple[str, str, int], int, int]],
        photos: list[tuple[int, Message, str]],
        start_pos: int,
    ) -> Callable[[int], Awaitable[tuple[PILImage.Image, str] | None]]:
        """Closure stepping the photo popup through a group's photos."""
        state = {"pos": start_pos}

        async def step(delta: int) -> tuple[PILImage.Image, str] | None:
            new_pos = state["pos"] + delta
            if new_pos < 0 or new_pos >= len(photos):
                return None
            if self._shutting_down or self._selected_id != thread_id:
                return None
            entry_index, _message, cache_key = photos[new_pos]
            path = self._media_ready.get(cache_key)
            if path is None:
                return None
            try:
                from .media import VIEWER_IMAGE_MAX_PX

                image = await run_off_ui(
                    load_display_image,
                    path,
                    VIEWER_IMAGE_MAX_PX[0],
                    VIEWER_IMAGE_MAX_PX[1],
                    draft=False,
                )
            except MediaError:
                return None
            state["pos"] = new_pos
            self._media_viewer_key = cache_key
            self._media_viewer_widget = entries[entry_index][1]
            self._media_manual_wanted.add(cache_key)
            widget = self._message_widgets.get(entries[entry_index][1])
            if widget is not None:
                self._media_manual_widgets.add(widget.widget_key)
            return image, f"{new_pos + 1}/{len(photos)}"

        return step

    async def _photo_viewer_closed(self, thread_id: str, message_id: str) -> None:
        viewed_key = self._media_viewer_widget
        self._media_viewer_key = None
        self._media_viewer_widget = None
        self._schedule_media_cull()
        # Viewer closed: its full-size decode can be collected.
        self._gc_mark_dirty()
        if viewed_key is not None:
            # Closing leaves the last viewed tile selected.
            widget = self._message_widgets.get(viewed_key)
            if widget is not None and str(widget.message.id):
                self._message_cursor_thread_id = thread_id
                self._message_cursor_id = str(widget.message.id)
                self._album_cursor[str(widget.message.id)] = widget._album_index
                message_id = str(widget.message.id)
                self._refresh_message_render(force=True)
        self.call_after_refresh(self._restore_action_focus, thread_id, message_id)

    def _message_widget_for(self, message: Message) -> MessageWidget | None:
        for key, widget in self._message_widgets.items():
            if key[0] == str(message.id) and key[1] == str(message.attachment_id):
                if widget.message is message or widget.message == message:
                    return widget
        return None

    def _inline_cell_size(self, widget: MessageWidget | None) -> Size:
        poster = widget._image_widget if widget is not None else None
        if poster is not None:
            size = poster.content_region.size
            if size.width > 0 and size.height > 0:
                return Size(size.width, size.height)
            size = poster.outer_size
            if size.width > 0 and size.height > 0:
                return Size(size.width, size.height)
        view = self.query_one("#conversation", ConversationView)
        available = view.content_region.width or view.size.width or 60
        return Size(max(1, min(60, available - 2)), 16)

    @staticmethod
    def _inline_pixel_size(cell_size: Size) -> tuple[int, int]:
        from textual_image._terminal import get_cell_size

        cell = get_cell_size()
        return (
            max(1, cell_size.width * max(1, cell.width)),
            max(1, cell_size.height * max(1, cell.height)),
        )

    def _stop_inline(
        self, *, restore: bool = True, release_manual: bool = False
    ) -> None:
        self._inline_pending_resize = None
        player = self._inline_player
        if player is None:
            return
        widget = player.message_widget
        if release_manual:
            self._media_manual_wanted.discard(player.cache_key)
            self._media_manual_widgets.discard(widget.widget_key)
        if restore and player.thread_id == self._selected_id:
            cell_size = (player.widget.cell_width, player.widget.cell_height)
            item_key = self._media_item_key(player.cache_key, widget.widget_key)
            self._media_cell_sizes[item_key] = cell_size
            self._media_displayed.add(item_key)
            widget._media_cell_size = cell_size
        self._inline_player = None
        player.stop(restore=restore)
        self._update_shortcuts()
        self._schedule_media_cull()
        # Playback closed: the player widget and its poster can be collected.
        self._gc_mark_dirty()

    def _inline_stopped(self, player: InlineVideoController) -> None:
        if self._inline_player is player:
            self._inline_player = None
        self._update_shortcuts()

    def _inline_failed(self, player: InlineVideoController, message: str) -> None:
        if self._inline_player is player:
            self._set_status(
                f"Inline video stopped: {message}",
                tone="error",
                priority=2,
                force=True,
            )

    def _inline_silent(self, player: InlineVideoController) -> None:
        if self._inline_missing_mpv_notified:
            return
        self._inline_missing_mpv_notified = True
        self._set_status(
            "mpv is not installed; playing video silently.",
            tone="busy",
            priority=1,
            force=True,
        )

    # -- inline audio player ------------------------------------------------

    def _stop_audio(self, *, restore: bool = True) -> None:
        """Stop and reap the audio player; optionally restore its row."""
        player = self._audio_player
        if player is None:
            return
        self._audio_player = None
        if self._audio_timer is not None:
            self._audio_timer.stop()
            self._audio_timer = None
        player.stop()
        if restore and player.thread_id == self._selected_id:
            self._refresh_media_item(player.thread_id, player.cache_key)
        self._update_shortcuts()
        self._schedule_media_cull()
        self._gc_mark_dirty()

    def _sync_audio_timer(self) -> None:
        """Run the 4 Hz row timer only while audio is actually playing."""
        player = self._audio_player
        if player is not None and not player.paused and not player.stopped:
            if self._audio_timer is None:
                self._audio_timer = self.set_interval(0.25, self._audio_tick)
        elif self._audio_timer is not None:
            self._audio_timer.stop()
            self._audio_timer = None

    def _audio_tick(self) -> None:
        player = self._audio_player
        if player is None or player.stopped:
            return
        if player.clock.error:
            message = player.clock.error
            self._stop_audio()
            self._set_status(
                f"Audio playback failed: {message}",
                tone="error", priority=2, force=True,
            )
            return
        if player.clock.ended:
            # End of audio returns to the start state.
            self._stop_audio()
            return
        self._refresh_audio_row()

    def _refresh_audio_row(self) -> None:
        """Repaint only the playing audio row, nothing else."""
        player = self._audio_player
        if player is None or player.stopped or player.thread_id != self._selected_id:
            return
        widget = self._message_widgets.get(player.widget_key)
        if widget is None:
            return
        state = "paused" if player.paused else "playing"
        widget.set_media_hint_text(
            audio_row_text(
                player.label,
                duration=player.duration,
                position=player.position(),
                state=state,
                width=self._media_row_width(),
            )
        )

    async def _toggle_audio(self, thread_id: str, message: Message) -> None:
        """'o' on an audio message: play, pause, resume or restart."""
        cache_key = self._cache_key_for(message)
        player = self._audio_player
        if (
            player is not None
            and not player.stopped
            and player.matches(thread_id, str(message.id), cache_key)
        ):
            if player.clock.ended:
                # Ended playback restarts from the beginning.
                self._stop_audio(restore=False)
            else:
                player.toggle_pause()
                self._sync_audio_timer()
                self._refresh_audio_row()
                self._update_shortcuts()
                return
        if not mpv_available():
            self._set_status(
                "mpv is not installed; audio cannot play here. F5 still saves the file.",
                tone="error", priority=2, force=True,
            )
            return
        if cache_key in self._media_failed:
            self._retry_media_download(message)
            self._set_status(
                "Retrying download...", tone="busy", priority=1, force=True
            )
            return
        if cache_key not in self._media_ready:
            self._retry_media_download(message)
            self._set_status(
                "Downloading audio...", tone="busy", priority=1, force=True
            )
            return
        path = self._media_ready[cache_key]
        duration = self._media_duration.get(cache_key, 0.0)
        if duration <= 0 and ffmpeg_available():
            try:
                duration = await run_off_ui(probe_video_duration, path)
                self._media_duration[cache_key] = duration
            except MediaError:
                duration = 0.0
        widget = self._message_widget_for(message)
        if widget is None:
            self._set_status(
                "The audio message is no longer visible.",
                tone="error", priority=2, force=True,
            )
            return
        # One player at a time: starting audio stops a video/GIF or other audio.
        self._stop_inline()
        self._stop_audio(restore=False)
        label = audio_label(caption_attachment_name(str(message.text)))
        player = AudioPlayer(
            thread_id=thread_id,
            message_id=str(message.id),
            cache_key=cache_key,
            widget_key=widget.widget_key,
            path=path,
            duration=duration,
            label=label,
            audio_output=self._inline_audio_output,
        )
        self._audio_player = player
        player.start()
        self._sync_audio_timer()
        self._refresh_audio_row()
        self._update_shortcuts()
        self._set_status(
            "Playing audio; o pauses, Esc stops, Left/Right seek 5 s.",
            priority=1, force=True,
        )

    def _start_inline_video(
        self,
        thread_id: str,
        message: Message,
        path: Path,
        metadata,
        loop: bool,
        *,
        start_position: float = 0.0,
    ) -> None:
        widget = self._message_widget_for(message)
        if widget is None:
            self._set_status(
                "The video message is no longer visible.",
                tone="error",
                priority=2,
                force=True,
            )
            return
        self._stop_inline()
        # One player at a time: starting a video stops any audio playback.
        self._stop_audio()
        cache_key = media_cache_key(thread_id, str(message.attachment_id))
        poster_hint = self._media_display_for(
            message, widget_key=widget.widget_key
        )[0] or "▶ video, press o to play"
        cell_size = self._inline_cell_size(widget)
        item_key = self._media_item_key(cache_key, widget.widget_key)
        remembered_size = (cell_size.width, cell_size.height)
        self._media_cell_sizes[item_key] = remembered_size
        self._media_displayed.add(item_key)
        widget._media_cell_size = remembered_size
        player = InlineVideoController(
            self,
            widget,
            thread_id=thread_id,
            message_id=str(message.id),
            cache_key=cache_key,
            path=path,
            metadata=metadata,
            loop=loop,
            poster_hint=poster_hint,
            cell_size=cell_size,
            pixel_size=self._inline_pixel_size(cell_size),
            kitty=self._kitty_graphics,
            start_position=start_position,
            audio_output=self._inline_audio_output,
            audio_available=mpv_available(),
            on_stop=self._inline_stopped,
            on_error=self._inline_failed,
            on_silent=self._inline_silent,
        )
        self._inline_player = player
        widget.show_inline_player(player.widget, player.hint_text)
        player.start()
        if not player.stopped and not player.silent_notified:
            self._set_status(
                "Playing inline; o pauses, Esc stops, f opens full screen.",
                priority=1,
                force=True,
            )
        self._update_shortcuts()

    async def _play_video(
        self,
        thread_id: str,
        message_id: str,
        path: Path,
        loop: bool,
        *,
        start_position: float = 0.0,
        message: Message | None = None,
    ) -> None:
        """Play inline when ffmpeg exists, otherwise use full-screen mpv."""
        if message is None:
            message = next(
                (m for m in self._current_messages if str(m.id) == str(message_id)),
                None,
            )
        if message is None:
            return
        cache_key = media_cache_key(thread_id, str(message.attachment_id))
        player = self._inline_player
        if (
            player is not None
            and player.matches(thread_id, str(message_id), cache_key)
            and start_position == 0.0
        ):
            player.toggle_pause()
            self._update_shortcuts()
            return
        if not ffmpeg_available():
            await self._play_video_fullscreen(
                thread_id,
                message_id,
                path,
                loop,
                start_position=start_position,
            )
            return
        try:
            metadata = await run_off_ui(probe_video_metadata, path)
        except MediaError as exc:
            self._set_status(
                f"Could not read video metadata: {exc}",
                tone="error",
                priority=2,
                force=True,
            )
            return
        self._media_duration[cache_key] = metadata.duration
        self._start_inline_video(
            thread_id,
            message,
            path,
            metadata,
            loop,
            start_position=start_position,
        )

    async def _open_selected_fullscreen(self) -> None:
        """Open the selected video in mpv at the inline position."""
        captured = self._action_message("full screen")
        if captured is None:
            return
        thread_id, message_id, message = captured
        entries, units = self._current_layout()
        selected = self._selected_entry(entries, units)
        if selected is not None:
            message = entries[selected[1]][0]
            message_id = str(message.id)
        else:
            active_idx = self._album_cursor.get(message_id, 0)
            parts = [m for m in self._current_messages if str(m.id) == message_id]
            if parts and active_idx < len(parts):
                message = parts[active_idx]
        kind = message.attachment_kind or "file"
        cache_key = self._cache_key_for(message)
        detected = self._media_detected.get(cache_key, kind)
        if not (detected in {"gif", "video"} or kind == "video"):
            self._set_status("Full screen is available for videos.", priority=1, force=True)
            return
        if cache_key not in self._media_ready:
            self._set_status("Download the video before playing it.", priority=1, force=True)
            return
        player = self._inline_player
        position = 0.0
        if (
            player is not None
            and player.matches(thread_id, str(message.id), cache_key)
        ):
            position = player.position()
        self._stop_inline()
        await self._play_video_fullscreen(
            thread_id,
            str(message.id),
            self._media_ready[cache_key],
            detected == "gif",
            start_position=position,
        )

    def _restart_inline_after_resize(
        self,
        old_player: InlineVideoController,
        position: float,
        generation: int,
    ) -> None:
        if (
            generation != self._inline_resize_generation
            or self._inline_player is not old_player
            or old_player.stopped
        ):
            return
        if self._modal_depth:
            self._inline_pending_resize = (old_player, position, generation)
            return
        message = next(
            (
                m
                for m in self._current_messages
                if str(m.id) == old_player.message_id
                and media_cache_key(old_player.thread_id, str(m.attachment_id))
                == old_player.cache_key
            ),
            None,
        )
        if message is None or self._selected_id != old_player.thread_id:
            self._stop_inline()
            return
        path = old_player.path
        metadata = old_player.metadata
        loop = old_player.loop
        thread_id = old_player.thread_id
        self._stop_inline()
        widget = self._message_widget_for(message)
        if widget is not None and widget._image_widget is not None:
            # The restored poster was pinned to the old player's cell box.
            # Let it auto-size once at the new terminal geometry before the
            # replacement player measures it.
            widget._image_widget.styles.width = "auto"
            widget._image_widget.styles.height = "auto"
            widget._image_widget.refresh(layout=True)
        self.call_after_refresh(
            self._start_inline_after_resize_layout,
            thread_id,
            message,
            path,
            metadata,
            loop,
            position,
            generation,
        )

    def _start_inline_after_resize_layout(
        self,
        thread_id: str,
        message: Message,
        path: Path,
        metadata,
        loop: bool,
        position: float,
        generation: int,
    ) -> None:
        if (
            generation != self._inline_resize_generation
            or self._inline_player is not None
            or self._selected_id != thread_id
            or self._shutting_down
        ):
            return
        self._start_inline_video(
            thread_id,
            message,
            path,
            metadata,
            loop,
            start_position=position,
        )

    async def _play_video_fullscreen(
        self,
        thread_id: str,
        message_id: str,
        path: Path,
        loop: bool,
        *,
        start_position: float = 0.0,
    ) -> None:
        """Play video/GIF in mpv with all safety and UX fixes."""
        if not mpv_available():
            self._set_status(
                "mpv is not installed; cannot play video. Press F5 to save it instead.",
                tone="error", priority=2, force=True,
            )
            return
        # Private input.conf binding ESC and q to quit.
        import tempfile
        conf_dir = Path(tempfile.mkdtemp(prefix="m-tui-mpv-"))
        input_conf = write_mpv_input_conf(conf_dir)
        # GIFs loop; videos don't.
        args = build_mpv_args(
            path, loop=loop, kitty_graphics=self._kitty_graphics,
            input_conf_path=input_conf,
            start_position=start_position,
        )
        # Capture scroll position and focus before suspending.
        view = self.query_one("#conversation", ConversationView)
        saved_scroll = view.scroll_offset
        saved_focus = self.focused
        self._set_status("Playing in mpv; press q or Esc to return.", priority=1, force=True)
        exit_code = 0
        try:
            with self.suspend():
                # No timeout: long videos must not be killed.
                result = subprocess.run(args, check=False)
                exit_code = result.returncode
        except OSError as exc:
            self._set_status(f"Could not launch mpv: {exc}", tone="error", priority=2, force=True)
        finally:
            # Cleanup the private input.conf.
            try:
                input_conf.unlink(missing_ok=True)
                conf_dir.rmdir()
            except OSError:
                pass
        # Nonzero exit shows a clear message.
        if exit_code != 0:
            self._set_status(
                f"mpv exited with code {exit_code}; returned to the chat.",
                tone="error", priority=2, force=True,
            )
        # Repaint without recomposing the app: refresh layout and re-send
        # only the image widgets so kitty re-transmits them.
        self.refresh(layout=True)
        self.call_after_refresh(self._restore_after_suspend, thread_id, message_id, saved_scroll, saved_focus)

    def _restore_after_suspend(self, thread_id: str, message_id: str, saved_scroll: Offset, saved_focus: object) -> None:
        """Restore scroll, focus, and re-send image widgets after mpv exits.

        Does NOT recompose the app — only refreshes layout and replaces
        image widgets so their terminal images are re-transmitted.
        """
        if self._shutting_down or self._selected_id != thread_id:
            return
        view = self.query_one("#conversation", ConversationView)
        view.scroll_to(x=saved_scroll.x, y=saved_scroll.y, animate=False)
        # Re-send image widgets: replace each ImageWidget with a fresh one
        # so the terminal re-receives the image data.
        self._resend_image_widgets()
        if (
            self._message_cursor_thread_id == thread_id
            and self._message_cursor_id == message_id
            and self._message_for_cursor() is not None
        ):
            view.focus()
        else:
            self.query_one("#composer", Input).focus()

    def _resend_image_widgets(self) -> None:
        """Replace each image widget with a fresh instance so kitty
        re-transmits the image data after the terminal was cleared by mpv."""
        for widget in self._message_widgets.values():
            if widget._inline_widget is not None:
                continue
            old_image = widget._image_widget
            if old_image is not None and widget._media_image is not None:
                # Create a fresh ImageWidget with the same PIL image.
                new_image = ImageWidget(widget._media_image, classes="message-media")
                try:
                    widget.mount(new_image, before=old_image)
                    _cleanup_image_widget(old_image)
                    old_image.remove()
                    widget._image_widget = new_image
                except Exception:
                    pass

    def _action_message(self, action: str) -> tuple[str, str, Message] | None:
        thread_id = self._selected_id
        message = self._message_for_cursor()
        if thread_id is None or self._message_cursor_id is None or message is None:
            self._set_status(
                f"Select a message before using {action}.",
                tone="error", priority=2, force=True,
            )
            return None
        if self._sending or self._transferring:
            self._set_status(
                "Another action is already in progress; your draft is safe.",
                tone="busy", priority=1, force=True,
            )
            return None
        if message.unsent:
            self._set_status(
                "Unsent messages are not actionable.",
                tone="busy", priority=1, force=True,
            )
            return None
        return thread_id, str(message.id), message

    def _restore_action_focus(self, thread_id: str, message_id: str) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._sending
            or self._transferring
            or self._selected_id != thread_id
        ):
            return
        if (
            self._message_cursor_thread_id == thread_id
            and self._message_cursor_id == message_id
            and self._message_for_cursor() is not None
        ):
            self.query_one("#conversation", ConversationView).focus()
        else:
            self.query_one("#composer", Input).focus()

    def _conversation_for(self, thread_id: str | None) -> Conversation | None:
        if thread_id is None:
            return None
        for conversation in self._conversations:
            if conversation.id == thread_id:
                return conversation
        return None

    def _title_for(self, thread_id: str) -> str:
        conversation = self._conversation_for(thread_id)
        return str(conversation.title) if conversation is not None else thread_id

    def _set_chat_chrome(self) -> None:
        if not self._ui_ready:
            return
        thread_id = self._selected_id
        title = self._title_for(thread_id) if thread_id is not None else "No conversation open"
        self._update_static_text(
            self.query_one("#chat-title", Static),
            Text(title, style="bold"),
            layout=False,
        )
        composer = self.query_one("#composer", Input)
        placeholder = (
            f"Message {title}" if thread_id is not None else "Select a conversation to reply"
        )
        if composer.placeholder != placeholder:
            composer.placeholder = placeholder
        disabled = self._sending or self._transferring or thread_id is None
        if composer.disabled != disabled:
            composer.disabled = disabled
        chat_open = thread_id is not None
        if self.screen.has_class("chat-open") != chat_open:
            self.screen.set_class(chat_open, "chat-open")
        self._update_shortcuts()

    def _clear_conversation_view(self) -> ConversationView:
        self._stop_inline()
        self._stop_audio(restore=False)
        view = self.query_one("#conversation", ConversationView)
        self._window_start = 0
        self._visible_media_entries = []
        self._message_layout = None
        self._message_widgets.clear()
        self._media_groups.clear()
        view.remove_children()
        return view

    def _render_welcome(self) -> None:
        view = self._clear_conversation_view()
        view.mount(Static(Text("Select a conversation and press Enter to read it.", style="#86aeb2")))
        view.mount(Static(Text("Nothing is opened automatically.", style="#527a80")))
        self._rendered_thread_id = None
        self._current_messages = []
        self._clear_message_selection()
        self._rendered_cursor_id = None
        self._update_history_status()

    def _render_loading(self) -> None:
        view = self._clear_conversation_view()
        view.mount(Static(Text("Loading messages...", style="#5eead4")))
        self._rendered_thread_id = None
        self._current_messages = []
        self._clear_message_selection()
        self._rendered_cursor_id = None
        self._update_history_status()

    def _render_messages(
        self,
        thread_id: str,
        messages: list[Message],
        *,
        preserve_scroll: bool = False,
        force: bool = False,
    ) -> None:
        selection_lost = False
        cursor_id = (
            self._message_cursor_id
            if self._message_cursor_thread_id == thread_id
            else None
        )
        if self._message_cursor_thread_id is not None and cursor_id is None:
            self._clear_message_selection()
            selection_lost = True
        elif cursor_id is not None and not any(m.id == cursor_id for m in messages):
            self._clear_message_selection()
            cursor_id = None
            selection_lost = True
        same_thread = self._rendered_thread_id == thread_id
        if (
            not force
            and same_thread
            and messages == self._current_messages
            and cursor_id == self._rendered_cursor_id
        ):
            # Even on an early return, a history hold must be re-applied:
            # photos loading above change virtual_size without a render.
            if thread_id in self._history_hold:
                self.call_after_refresh(self._apply_history_hold, thread_id)
            return
        # A cursor move between standalone text rows only changes two styles.
        if (
            same_thread and not selection_lost and preserve_scroll
            and cursor_id != self._rendered_cursor_id
            and messages == self._current_messages
            and (not force or messages is self._current_messages)
        ):
            changed = [mid for mid in (self._rendered_cursor_id, cursor_id) if mid]
            rows = [self._message_widgets.get((mid, "", 0)) for mid in changed]
            if all(row is not None and row._album_size == 1 for row in rows):
                for row in rows:
                    selected = row.message.id == cursor_id
                    row.update(row.message, selected=selected)
                    row.set_album_active(selected)
                self._rendered_cursor_id = cursor_id
                self._update_shortcuts()
                return
        if (
            not force
            and not selection_lost
            and same_thread
            and cursor_id == self._rendered_cursor_id
            and self._append_plain_messages(
                thread_id, messages, cursor_id, preserve_scroll=preserve_scroll
            )
        ):
            return
        view = self.query_one("#conversation", ConversationView)
        scroll_offset = view.scroll_offset if preserve_scroll and same_thread else None
        # detect if user is at the bottom before re-render.  Exact test:
        # a 2-row tolerance would match one wheel notch and snap back.
        was_at_bottom = False
        if same_thread and preserve_scroll:
            was_at_bottom = not self._selection_owns_scroll() and (
                view.is_pinned
                or view.scroll_offset.y >= view.max_scroll_y
            )

        # Keep the full model for selection, save and refresh. Mount only
        # recent rows on open, then grow backwards in complete album units.
        if messages is self._current_messages:
            entries, units = self._current_layout()
        else:
            entries = self._compute_widget_keys(messages)
            units = compute_media_groups(entries)
            self._message_layout = (entries, units)
        start = 0
        if not same_thread or not self._current_messages:
            if len(messages) > max(120, view.size.height * 4):
                start = max(0, len(messages) - max(32, view.size.height * 2))
        elif self._window_start:
            first = self._current_messages[self._window_start].id
            start = next((i for i, m in enumerate(messages) if m.id == first),
                         min(self._window_start, max(0, len(messages) - 32)))
        if start and cursor_id is not None:
            for i in range(start):
                if messages[i].id == cursor_id:
                    start = max(0, i - 24)
                    break
        if start:
            first_unit = next(i for i, unit in enumerate(units) if unit[-1] >= start)
            units = units[first_unit:]
            start = units[0][0]
        self._window_start = start
        self._visible_media_entries = [e for e in entries[start:] if e[0].attachment_id]
        desired_keys = [key for _, key, _, _ in entries[start:]]
        player = self._inline_player
        if player is not None and (
            not same_thread
            or not any(
                key[0] == player.message_id
                and media_cache_key(thread_id, key[1]) == player.cache_key
                for key in desired_keys
            )
        ):
            self._stop_inline()
        audio = self._audio_player
        if audio is not None and (
            not same_thread
            or not any(
                key[0] == audio.message_id
                and media_cache_key(thread_id, key[1]) == audio.cache_key
                for key in desired_keys
            )
        ):
            self._stop_audio(restore=False)

        if not same_thread:
            self._message_widgets.clear()
            self._media_groups.clear()
            view.remove_children()
            if not messages:
                view.mount(Static(Text("No messages yet. Say hello.", style="#86aeb2")))

        desired_mode: dict[tuple[str, str, int], str] = {}
        unit_of_key: dict[tuple[str, str, int], int] = {}
        for unit_index, unit in enumerate(units):
            mode = "tile" if len(unit) >= 2 else "single"
            for entry_index in unit:
                key = entries[entry_index][1]
                desired_mode[key] = mode
                unit_of_key[key] = unit_index
        group_units = [ui for ui, unit in enumerate(units) if len(unit) >= 2]

        matched: dict[int, MediaGroup] = {}
        if same_thread:
            used: set[int] = set()
            # A tile belongs to at most one old group. Count only groups
            # sharing tiles, preserving the old order for equal overlaps.
            owner = {
                key: index for index, group in enumerate(self._media_groups)
                for key in group.tile_keys
            }
            for unit_index in group_units:
                overlaps: dict[int, int] = {}
                for i in units[unit_index]:
                    index = owner.get(entries[i][1])
                    if index is not None and id(self._media_groups[index]) not in used:
                        overlaps[index] = overlaps.get(index, 0) + 1
                if overlaps:
                    best = min(overlaps, key=lambda index: (-overlaps[index], index))
                    matched[unit_index] = self._media_groups[best]
                    used.add(id(self._media_groups[best]))
            # Drop groups that no longer match any desired group.
            for group in list(self._media_groups):
                if id(group) in used:
                    continue
                for key in group.tile_keys:
                    widget = self._message_widgets.pop(key, None)
                    if widget is not None:
                        widget.remove()
                group.tile_keys = []
                group.tiles.clear()
                group.remove()
            self._media_groups = [g for g in self._media_groups if id(g) in used]

            # Remove stale widgets and widgets in the wrong mode or parent.
            for key, widget in list(self._message_widgets.items()):
                mode = desired_mode.get(key)
                if mode is None:
                    self._message_widgets.pop(key, None)
                    widget.remove()
                    continue
                parent_group = (
                    widget.parent if isinstance(widget.parent, MediaGroup) else None
                )
                if mode == "single" and parent_group is not None:
                    self._message_widgets.pop(key, None)
                    if key in parent_group.tile_keys:
                        parent_group.tile_keys.remove(key)
                    parent_group.tiles.pop(key, None)
                    widget.remove()
                elif mode == "tile":
                    group = matched.get(unit_of_key[key])
                    if parent_group is not group:
                        self._message_widgets.pop(key, None)
                        if parent_group is not None:
                            if key in parent_group.tile_keys:
                                parent_group.tile_keys.remove(key)
                            parent_group.tiles.pop(key, None)
                        widget.remove()

            # Remove any non-message placeholder (e.g. "No messages yet.
            # Say hello.") now that real messages exist in this thread.
            if messages:
                for child in list(view.children):
                    if isinstance(child, Static) and not isinstance(child, MessageWidget):
                        child.remove()

        new_rows: list[Widget] = []
        previous_top: Widget | None = None
        pending_groups: list[tuple[MediaGroup, list[int]]] = []
        for unit_index, unit in enumerate(units):
            if len(unit) >= 2:
                group = matched.get(unit_index)
                if group is None:
                    group = MediaGroup()
                    self._media_groups.append(group)
                top: Widget = group
                pending_groups.append((group, unit))
            else:
                top = self._update_single(entries, unit[0], cursor_id)
            if top.parent is not view:
                new_rows.append(top)
                continue
            if new_rows:
                view.mount(*new_rows, before=top)
                new_rows.clear()
            previous_top = top
        if new_rows:
            if previous_top is None:
                view.mount(*new_rows, before=0)
            else:
                view.mount(*new_rows, after=previous_top)
        # Fill groups only after they are mounted: mounting first makes
        # is_attached true synchronously, so applies never run stale.
        for group, unit in pending_groups:
            self._apply_group(group, thread_id, entries, unit, cursor_id, view)

        self._current_messages = list(messages)
        self._rendered_thread_id = thread_id
        self._rendered_cursor_id = cursor_id
        self._update_shortcuts()
        self._update_history_status()
        if selection_lost:
            if view.has_focus or (self._selected_id is not None and self.focused is None):
                self.call_after_refresh(self._restore_composer_focus, thread_id)
        if scroll_offset is None:
            self.call_after_refresh(self._scroll_to_end, thread_id)
        elif was_at_bottom:
            # stay at bottom as pictures load and grow.
            self.call_after_refresh(self._scroll_to_end, thread_id)
        elif thread_id in self._history_hold:
            # A history hold is active: keep the held widget at its row
            # instead of restoring the old offset (which would be wrong
            # after prepending, and again after photos load above).
            self.call_after_refresh(self._apply_history_hold, thread_id)
        else:
            self.call_after_refresh(self._restore_message_scroll, thread_id, scroll_offset)
        self.call_after_refresh(self._schedule_media_cull)

    def _append_plain_messages(
        self,
        thread_id: str,
        messages: list[Message],
        cursor_id: str | None,
        *,
        preserve_scroll: bool,
    ) -> bool:
        """Mount only plain messages appended to an unchanged prefix."""
        old_messages = self._current_messages
        added = messages[len(old_messages):]
        if (
            self._rendered_thread_id != thread_id
            or thread_id in self._history_hold
            or not old_messages
            or not added
            or messages[:len(old_messages)] != old_messages
        ):
            return False
        old_ids = {str(message.id) for message in old_messages}
        added_ids = [str(message.id) for message in added]
        if (
            any(not message.id or message.attachment_id for message in added)
            or len(set(added_ids)) != len(added_ids)
            or old_ids.intersection(added_ids)
        ):
            return False

        view = self.query_one("#conversation", ConversationView)
        scroll_offset = view.scroll_offset if preserve_scroll else None
        was_at_bottom = preserve_scroll and not self._selection_owns_scroll() and (
            view.is_pinned or view.scroll_offset.y >= view.max_scroll_y
        )
        rows = []
        for message in added:
            key = (str(message.id), "", 0)
            widget = self._build_message_widget(message, cursor_id, key)
            self._message_widgets[key] = widget
            rows.append(widget)
        view.mount(*rows)
        self._message_layout = None

        self._current_messages = list(messages)
        self._rendered_thread_id = thread_id
        self._rendered_cursor_id = cursor_id
        self._update_shortcuts()
        self._update_history_status()
        if scroll_offset is None or was_at_bottom:
            self.call_after_refresh(self._scroll_to_end, thread_id)
        elif thread_id in self._history_hold:
            self.call_after_refresh(self._apply_history_hold, thread_id)
        else:
            self.call_after_refresh(self._restore_message_scroll, thread_id, scroll_offset)
        if any(message.attachment_id for message in messages):
            self.call_after_refresh(self._schedule_media_cull)
        return True

    def _update_single(
        self,
        entries: list[tuple[Message, tuple[str, str, int], int, int]],
        entry_index: int,
        cursor_id: str | None,
    ) -> MessageWidget:
        """Update or create the standalone widget for one entry."""
        msg, key, album_idx, album_size = entries[entry_index]
        media_text, media_image, media_kind, cell_size = (
            self._media_display_for_widget(msg, key)
        )
        selected = bool(msg.id) and str(msg.id) == cursor_id
        active_idx = self._album_cursor.get(str(msg.id), 0)
        is_active = selected and album_idx == active_idx
        existing = self._message_widgets.get(key)
        if existing is not None and not isinstance(existing.parent, MediaGroup):
            existing.update(
                msg, selected=selected,
                album_index=album_idx, album_size=album_size,
                media_text=media_text, media_image=media_image,
                media_kind=media_kind, media_cell_size=cell_size,
            )
            existing.set_album_active(is_active)
            return existing
        widget = self._build_message_widget(msg, cursor_id, key, album_idx, album_size)
        widget.set_album_active(is_active)
        self._message_widgets[key] = widget
        return widget

    def _make_tile(self, spec: TileSpec) -> MessageWidget:
        return MessageWidget(
            spec.message,
            widget_key=spec.key,
            selected=spec.selected,
            album_index=spec.album_index,
            album_size=spec.album_size,
            media_text=spec.media_text,
            media_image=spec.media_image,
            media_kind=spec.media_kind,
            media_cell_size=spec.box,
            tile_mode=True,
        )

    def _apply_group(
        self,
        group: MediaGroup,
        thread_id: str,
        entries: list[tuple[Message, tuple[str, str, int], int, int]],
        unit: list[int],
        cursor_id: str | None,
        view: ConversationView,
    ) -> None:
        """Recompute one group's tiles and apply them in place."""
        available = max(
            1, (view.content_region.width or view.size.width or self._width or 60) - 2
        )
        album_index = self._album_cursor.get(cursor_id, 0) if cursor_id else 0
        specs: list[TileSpec] = []
        for entry_index in unit:
            msg, key, aidx, asize = entries[entry_index]
            media_text, media_image, media_kind, remembered = (
                self._media_display_for_widget(msg, key)
            )
            selected = (
                bool(msg.id) and str(msg.id) == cursor_id and aidx == album_index
            )
            box = self._tile_box_size(media_image, remembered, available)
            specs.append(
                TileSpec(
                    key=key,
                    message=msg,
                    album_index=aidx,
                    album_size=asize,
                    selected=selected,
                    media_text=media_text,
                    media_image=media_image,
                    media_kind=media_kind,
                    box=box,
                )
            )
        first = entries[unit[0]][0]
        quote = None
        if first.reply_to is not None:
            quote = f"Reply to {first.reply_to.sender}: {first.reply_to.text}"
        group.apply(
            specs,
            header=self._group_header_text(first),
            quote=quote,
            counter=group_counter_text(specs),
            widgets=self._message_widgets,
            make_tile=self._make_tile,
        )

    def _reapply_group(self, group: MediaGroup) -> None:
        """Re-apply a group after its media state changed (load, cull, resize)."""
        thread_id = self._selected_id
        if thread_id is None or self._rendered_thread_id != thread_id:
            return
        entries, units = self._current_layout()
        keys = set(group.tile_keys)
        if not keys:
            return
        cursor_id = (
            self._message_cursor_id
            if self._message_cursor_thread_id == thread_id
            else None
        )
        view = self.query_one("#conversation", ConversationView)
        for unit in units:
            if len(unit) < 2:
                continue
            if keys & {entries[i][1] for i in unit}:
                self._apply_group(group, thread_id, entries, unit, cursor_id, view)
                return

    def _build_message_widget(
        self,
        message: Message,
        cursor_id: str | None,
        widget_key: tuple[str, str, int],
        album_index: int = 0,
        album_size: int = 1,
    ) -> MessageWidget:
        media_text, media_image, media_kind, cell_size = (
            self._media_display_for_widget(message, widget_key)
        )
        active_album_idx = self._album_cursor.get(str(message.id), 0)
        return MessageWidget(
            message,
            widget_key=widget_key,
            selected=bool(message.id) and str(message.id) == cursor_id,
            album_index=album_index,
            album_size=album_size,
            media_text=media_text,
            media_image=media_image,
            media_kind=media_kind,
            media_cell_size=cell_size,
        )

    def _current_layout(self):
        """Reuse album membership while navigating the same message snapshot."""
        if self._message_layout is None:
            entries = self._compute_widget_keys(self._current_messages)
            self._message_layout = (entries, compute_media_groups(entries))
        return self._message_layout

    def _compute_widget_keys(
        self, messages: list[Message]
    ) -> list[tuple[Message, tuple[str, str, int], int, int]]:
        """compute (message, widget_key, album_index, album_size) for each.

        Messages sharing the same id form an album; each attachment gets its
        own widget keyed by (id, attachment_id, occurrence).
        """
        result: list[tuple[Message, tuple[str, str, int], int, int]] = []
        # Group by message id to compute album sizes.
        id_counts: dict[str, int] = {}
        for m in messages:
            mid = str(m.id)
            id_counts[mid] = id_counts.get(mid, 0) + 1
        id_seen: dict[str, int] = {}
        att_seen: dict[tuple[str, str], int] = {}
        for m in messages:
            mid = str(m.id)
            aid = str(m.attachment_id)
            idx = id_seen.get(mid, 0)
            id_seen[mid] = idx + 1
            occ_key = (mid, aid)
            occ = att_seen.get(occ_key, 0)
            att_seen[occ_key] = occ + 1
            album_size = id_counts[mid]
            widget_key = (mid, aid, occ)
            result.append((m, widget_key, idx, album_size))
        return result

    # -- media group helpers ------------------------------------------------

    def _view_region(self, widget) -> Region:
        """Widget region in the conversation view's scroll content coordinates.

        ``virtual_region`` is relative to the immediate parent; tiles live
        inside a MediaGroup, so accumulate offsets up to the scroll view.
        """
        region = widget.virtual_region
        node = widget.parent
        while node is not None and not isinstance(node, ConversationView):
            region = region.translate(node.virtual_region.offset)
            node = node.parent
        return region

    def _tile_box_size(
        self,
        media_image: object | None,
        remembered: tuple[int, int] | None,
        available: int,
    ) -> tuple[int, int]:
        """Media box (columns, rows) for one tile.

        Loaded pictures keep their aspect ratio at TILE_HEIGHT rows, capped
        at the available width and never upscaled beyond real pixels.
        Unloaded or culled items keep their remembered box, defaulting to
        TILE_DEFAULT_WIDTH x TILE_HEIGHT.
        """
        max_width = max(1, available - 2 * TILE_PADDING)
        if media_image is not None:
            from textual_image._terminal import get_cell_size

            cell = get_cell_size()
            pw, ph = media_image.size
            if pw <= 0 or ph <= 0:
                return min(TILE_DEFAULT_WIDTH, max_width), TILE_HEIGHT
            width = TILE_HEIGHT * cell.height * pw / ph / cell.width
            height = float(TILE_HEIGHT)
            scale = min(
                1.0,
                pw / max(1.0, width * cell.width),
                ph / max(1.0, height * cell.height),
            )
            box_w = max(1, round(width * scale))
            box_h = max(1, round(height * scale))
            if box_w > max_width:
                box_w = max_width
                box_h = max(1, round(box_w * cell.width * ph / pw / cell.height))
            return box_w, box_h
        if remembered is not None:
            rw, rh = remembered
            return max(1, min(rw, max_width)), max(1, rh)
        return min(TILE_DEFAULT_WIDTH, max_width), TILE_HEIGHT

    def _group_header_text(self, message: Message) -> Text:
        """One sender line for a group, with any real caption text once."""
        line = Text()
        sender = str(message.sender)
        line.append(sender, style="bold #5eead4" if sender == "You" else "bold #f0abfc")
        text = str(message.text)
        kind = message.attachment_kind or "file"
        if message.attachment_id and _is_generated_caption(text, kind):
            text = ""
        if text:
            line.append("  ")
            line.append(text)
        return line

    def _selected_entry(
        self,
        entries: list[tuple[Message, tuple[str, str, int], int, int]],
        units: list[list[int]],
    ) -> tuple[int, int] | None:
        """(unit index, entry index) of the selected tile, if any."""
        cursor = self._message_cursor_id
        if cursor is None or self._message_cursor_thread_id != self._selected_id:
            return None
        album_index = self._album_cursor.get(cursor, 0)
        fallback: tuple[int, int] | None = None
        for unit_index, unit in enumerate(units):
            for entry_index in unit:
                message = entries[entry_index][0]
                if str(message.id) != cursor:
                    continue
                if fallback is None:
                    fallback = (unit_index, entry_index)
                if entries[entry_index][2] == album_index:
                    return unit_index, entry_index
        return fallback

    def _nav_units(
        self,
        entries: list[tuple[Message, tuple[str, str, int], int, int]],
        units: list[list[int]],
    ) -> list[list[int]]:
        """Units that can take the selection (they contain a message id)."""
        result = []
        for unit in units:
            selectable = [i for i in unit if str(entries[i][0].id)]
            if selectable:
                result.append(selectable)
        return result

    def _scroll_to_end(self, thread_id: str) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._rendered_thread_id != thread_id
        ):
            return
        # Anchoring keeps the newest message in view while pictures load and grow.
        self.query_one("#conversation", ConversationView).anchor()

    def _restore_message_scroll(self, thread_id: str, offset: Offset) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._rendered_thread_id != thread_id
        ):
            return
        if self._selection_owns_scroll():
            # The offset was captured before the selection scroll ran;
            # restoring it would undo that scroll (scroll_to defers the
            # actual move by another refresh when immediate is False).
            return
        self.query_one("#conversation", ConversationView).scroll_to(
            x=offset.x, y=offset.y, animate=False,
        )

    def _render_load_error(self, thread_id: str, exc: Exception) -> None:
        if self._rendered_thread_id == thread_id:
            return
        view = self._clear_conversation_view()
        view.mount(Static(Text("Could not load messages.", style="bold #fda4af")))
        view.mount(Static(Text(self._exception_text(exc))))
        view.mount(Static(Text("Press Ctrl+r to retry or Esc to go back.", style="#86aeb2")))
        self._update_history_status()

    async def _refresh_conversations(self, *, manual: bool = False, connecting: bool = False) -> bool:
        if self._shutting_down or self._modal_depth:
            return False
        self._conversation_generation += 1
        generation = self._conversation_generation
        self._refreshing = True
        if connecting or manual:
            self._set_status(
                "Connecting..." if connecting else "Refreshing conversations...",
                tone="busy", priority=0, force=manual,
            )
        conversations: list[Conversation] | None = None
        error: Exception | None = None
        try:
            async with self._backend_lock:
                if (
                    self._shutting_down
                    or self._modal_depth
                    or generation != self._conversation_generation
                ):
                    return False
                await self._ensure_started_locked()
                conversations = await self.backend.conversations()
        except Exception as exc:
            error = exc
        finally:
            if generation == self._conversation_generation:
                self._refreshing = False

        if (
            self._shutting_down
            or self._modal_depth
            or generation != self._conversation_generation
        ):
            return False
        if error is not None:
            self._set_status(
                f"Refresh failed: {self._exception_text(error)}. Press Ctrl+r to retry.",
                tone="error", priority=2, force=manual,
            )
            return False

        updated = list(conversations or [])
        changed = updated != self._conversations
        self._conversations = updated
        self._save_draft()
        if changed:
            await self._rebuild_inbox()
            self._set_chat_chrome()
        # A refresh that works again clears its own earlier error, nothing else.
        recovered = str(self.query_one("#status", Static).content).startswith("Refresh failed")
        self._set_status(
            f"{len(self._conversations)} conversations. Enter opens a chat; / searches.",
            tone="ok", priority=1 if manual else 0, force=recovered,
        )
        return True

    async def _load_messages(
        self,
        thread_id: str,
        *,
        generation: int | None = None,
        preserve_scroll: bool = False,
    ) -> None:
        if self._shutting_down or self._modal_depth:
            return
        if generation is None:
            self._message_generation += 1
            generation = self._message_generation
        self._loading_messages = True
        messages: list[Message] | None = None
        error: Exception | None = None
        try:
            async with self._backend_lock:
                if (
                    self._shutting_down
                    or self._modal_depth
                    or generation != self._message_generation
                ):
                    return
                if thread_id != self._selected_id:
                    return
                await self._ensure_started_locked()
                messages = await self.backend.messages(thread_id)
        except Exception as exc:
            error = exc
        finally:
            if generation == self._message_generation:
                self._loading_messages = False

        if (
            self._shutting_down
            or self._modal_depth
            or generation != self._message_generation
            or thread_id != self._selected_id
        ):
            return
        if error is not None:
            self._render_load_error(thread_id, error)
            self._set_status(
                f"Could not load messages: {self._exception_text(error)}. Press Ctrl+r to retry.",
                tone="error", priority=2,
            )
            return
        new_messages = list(messages or [])
        player = self._inline_player
        if player is not None and player.thread_id == thread_id:
            current = next(
                (m for m in new_messages if str(m.id) == player.message_id),
                None,
            )
            kind = (current.attachment_kind or "file") if current is not None else "file"
            detected = self._media_detected.get(player.cache_key, kind)
            kind_changed = kind not in {"video", "gif"} and not (
                player.loop and kind == "image" and detected == "gif"
            )
            if (
                current is None
                or current.unsent
                or not current.attachment_id
                or kind_changed
                or media_cache_key(thread_id, str(current.attachment_id))
                != player.cache_key
            ):
                self._stop_inline()
        audio = self._audio_player
        if audio is not None and audio.thread_id == thread_id:
            current = next(
                (m for m in new_messages if str(m.id) == audio.message_id),
                None,
            )
            if (
                current is None
                or current.unsent
                or not current.attachment_id
                or (current.attachment_kind or "") != "audio"
                or media_cache_key(thread_id, str(current.attachment_id))
                != audio.cache_key
            ):
                self._stop_audio(restore=False)
        cursor_id = (
            self._message_cursor_id
            if self._message_cursor_thread_id == thread_id
            else None
        )
        selection_stable = (
            cursor_id == self._rendered_cursor_id
            and not (self._message_cursor_thread_id is not None and cursor_id is None)
            and (
                cursor_id is None
                or any(message.id == cursor_id for message in new_messages)
            )
        )
        if (
            self._rendered_thread_id == thread_id
            and new_messages == self._current_messages
            and selection_stable
        ):
            if thread_id in self._history_hold:
                self.call_after_refresh(self._apply_history_hold, thread_id)
            self._retry_pending_media_after_refresh(thread_id, new_messages)
            return
        # Index once per changed snapshot instead of scanning it per attachment.
        by_part = {(m.id, m.attachment_id): m for m in new_messages}
        for old in self._current_messages:
            if not old.attachment_id or not old.id:
                continue
            match = by_part.get((old.id, old.attachment_id)) or by_part.get((old.id, ""))
            if match is None:
                # Message dropped out of the loaded window entirely — do NOT
                # delete the cache; it may still exist on the backend.
                continue
            # Message is still present. Delete cache only if it was unsent
            # or its attachment was removed.
            if match.unsent or (old.attachment_id and not match.attachment_id):
                self._invalidate_media_for_unsent(thread_id, old)
        self._render_messages(thread_id, new_messages, preserve_scroll=preserve_scroll)
        self._retry_pending_media_after_refresh(thread_id, new_messages)
        self._set_status(
            f"{len(new_messages)} messages. Enter sends; Esc goes back.",
            tone="ok", priority=0 if preserve_scroll else 1,
        )

    # -- older-message history ---------------------------------------------

    # Minimum pause (seconds) since the last user input before a retry
    # after a failed history request is allowed.
    HISTORY_KEY_THROTTLE = 0.4

    def _update_history_status(self) -> None:
        """Refresh the status row above the message list."""
        if not self._ui_ready:
            return
        status = self.query_one("#history-status", Static)
        thread_id = self._selected_id
        force = bool(self._history_hold)
        if thread_id is None or self._rendered_thread_id != thread_id:
            self._update_static_text(status, Text(""), force=force)
            status.set_class(False, "-loading")
            status.set_class(False, "-error")
            return
        if thread_id in self._history_loading:
            self._update_static_text(
                status, Text("Loading older messages…", style="#5eead4"), force=force
            )
            status.set_class(True, "-loading")
            status.set_class(False, "-error")
            return
        status.set_class(False, "-loading")
        if not self._window_start and thread_id in self._history_exhausted:
            self._update_static_text(
                status, Text("Start of conversation", style="#86aeb2"), force=force
            )
            status.set_class(False, "-error")
            return
        error = self._history_error.get(thread_id)
        if error is not None:
            self._update_static_text(
                status, Text(f"{error} — scroll up to retry", style="#fecdd3"),
                force=force,
            )
            status.set_class(True, "-error")
            return
        status.set_class(False, "-error")
        if not self._current_messages:
            self._update_static_text(
                status, Text("Scroll up to load messages", style="#86aeb2"), force=force
            )
        else:
            self._update_static_text(status, Text(""), force=force)

    def _can_load_history(self, thread_id: str) -> bool:
        """True when a history request may be started for this thread."""
        if self._shutting_down or self._modal_depth:
            return False
        if thread_id != self._selected_id:
            return False
        if self._rendered_thread_id != thread_id:
            return False
        if thread_id in self._history_loading:
            return False
        if self._local_page_pending:
            return False
        return bool(self._window_start) or thread_id not in self._history_exhausted

    def _finish_local_page(self, thread_id: str) -> None:
        self._local_page_pending = False
        self._apply_history_hold(thread_id)

    def _trigger_history_load(self) -> None:
        """Entry point for every user-action trigger.

        Only one request per chat at a time; repeats while loading are
        ignored.  Records whether the request was made at the actual top
        (y <= 0) so a pin_required response can be deferred when the user
        is merely approaching the top.
        """
        thread_id = self._selected_id
        if thread_id is None or not self._can_load_history(thread_id):
            return
        view = self.query_one("#conversation", ConversationView)
        if self._window_start:
            self._local_page_pending = True
            self._capture_history_hold(thread_id)
            self._window_start = max(0, self._window_start - max(24, view.size.height))
            self._render_messages(
                thread_id, self._current_messages, preserve_scroll=True, force=True
            )
            self.call_after_refresh(self._finish_local_page, thread_id)
            return
        self._history_request_at_top = view.scroll_offset.y <= 0
        self._history_error.pop(thread_id, None)
        self._history_loading.add(thread_id)
        self._history_generation += 1
        generation = self._history_generation
        self._update_history_status()
        self.run_worker(
            self._load_older_messages(thread_id, generation),
            name="m-tui-history",
            exclusive=False,
            exit_on_error=False,
        )

    def _release_history_hold(self) -> None:
        """Drop the place-hold: the user scrolled, selected, or switched."""
        thread_id = self._selected_id
        if thread_id is not None:
            self._history_hold.pop(thread_id, None)

    def _mark_user_scroll_intent(self) -> None:
        """Mark that the user initiated a scroll (wheel/key/scrollbar).

        Sets both the gesture-tracking timestamp (for the 0.4 s retry gap)
        and the scroll-intent timestamp (for the ~1 s user-caused window).
        """
        now = time.monotonic()
        self._last_user_input_time = now
        self._user_scroll_intent_at = now

    def _on_conversation_scroll(self, old_y: float = 0.0, new_y: float = 0.0) -> None:
        """Handle a scroll position change in the conversation view.

        Called from ConversationView.watch_scroll_y with the old and new
        scroll_y values.  When a history hold exists, moves the hold by the
        scroll delta instead of dropping it, so an insertion's layout can
        still be compensated.  Checks whether an upward user movement near
        the top should load older messages; only movement caused by a fresh
        user intent (wheel/key/scrollbar within ~1 s) counts.
        """
        # Any scroll movement (including animated scrolls) counts as
        # activity: idle-time GC collections must not interrupt it.
        gc_tune.note_input()
        if self._visible_media_entries or self._media_active:
            self._schedule_media_cull()
        delta = new_y - old_y
        if delta == 0:
            return
        # Move the history hold by the user's scroll delta rather than
        # dropping it.  Only for user-caused scrolls; programmatic
        # adjustments (_history_scroll_adjustment) don't move the hold.
        if not self._history_scroll_adjustment:
            self._move_history_hold(delta)
        # Only upward movement can trigger a history load.
        if delta >= 0:
            return
        # History-hold adjustments are programmatic; never load from them.
        if self._history_scroll_adjustment:
            return
        # Only scrolls caused by a fresh user intent count.  This is a
        # positive signal: wheel, key, and scrollbar handlers mark intent;
        # programmatic scrolls (opening, clamping, photo resize) don't.
        if time.monotonic() - self._user_scroll_intent_at > 1.0:
            return
        self._maybe_load_history_near_top()

    def _move_history_hold(self, delta: float) -> None:
        """Move the history hold's row offset by a user scroll delta.

        When the user scrolls by ``delta`` (positive = down), the held
        widget's row within the viewport changes by ``-delta``.  Updating
        the offset keeps the hold tracking the user's new position so a
        pending insertion can still be compensated.
        """
        thread_id = self._selected_id
        if thread_id is None:
            return
        hold = self._history_hold.get(thread_id)
        if hold is None:
            return
        widget_key, row_offset = hold
        self._history_hold[thread_id] = (widget_key, row_offset - delta)

    def _maybe_load_history_near_top(self) -> None:
        """Shared near-top history load trigger for all user upward movement.

        Called from the wheel handler (via _on_conversation_scroll), key
        handlers, and scrollbar-driven scrolls.  Loads older messages when
        the view is within one viewport height of the top, subject to the
        gesture rules: one request at a time, no retry after a non-success
        result without a >0.4 s pause at the actual top, and deferred
        pin_required only opening the dialog at y <= 0.
        """
        thread_id = self._selected_id
        if thread_id is None or not self._can_load_history(thread_id):
            return
        view = self.query_one("#conversation", ConversationView)
        scroll_y = view.scroll_offset.y
        viewport_height = (
            view.scrollable_content_region.height
            or view.content_region.height
            or view.size.height
            or 24
        )
        if viewport_height <= 0:
            return
        # Near top = within one viewport height of y=0.
        if scroll_y > viewport_height:
            return
        if self._window_start:
            self._trigger_history_load()
            return
        at_actual_top = scroll_y <= 0

        # A deferred pin_required opens the dialog at the actual top.
        # Reaching the top in the same spin is enough (no pause required);
        # this check comes before the gesture-failed gate so the deferred
        # dialog is not blocked by it.
        if self._history_pin_deferred:
            if not at_actual_top:
                return
            self._history_pin_deferred = False
            self._history_gesture_failed = False
            self._history_generation += 1
            generation = self._history_generation
            self.run_worker(
                self._show_pin_dialog(thread_id, generation),
                name="m-tui-history-pin",
                exclusive=False,
                exit_on_error=False,
            )
            return

        # After a non-success result, the same continuous gesture must not
        # retry: require a >0.4 s pause since the last input AND y <= 0.
        if self._history_gesture_failed:
            now = time.monotonic()
            if now - self._last_user_input_time <= self.HISTORY_KEY_THROTTLE:
                return
            if not at_actual_top:
                return
            # Retry is allowed now; clear the flag so a failure of this
            # request sets it again.
            self._history_gesture_failed = False

        self._trigger_history_load()

    def _on_history_layout_changed(self) -> None:
        """Called by ConversationView._size_updated after super().

        virtual_region reads from the compositor map, which is updated
        after the layout pass.  The apply is deferred via
        call_after_refresh so it reads current positions.
        """
        self._schedule_media_cull()
        thread_id = self._selected_id
        if thread_id is None or thread_id not in self._history_hold:
            return
        if self._rendered_thread_id != thread_id:
            return
        self.call_after_refresh(self._apply_history_hold, thread_id)

    def _on_history_virtual_size_changed(self, delta: int) -> None:
        """Called by ConversationView.watch_virtual_size during layout.

        Shift scroll_y by the virtual-height delta so content that grew
        above the viewport stays at the same screen row in the same paint
        cycle.  Also stops any running scroll animation and shifts its
        target by the same delta, so the animation does not drag the view
        to a stale absolute position after the insertion.  Only acts while
        a history hold is active; the deferred _apply_history_hold
        fine-tunes afterwards using exact positions.
        """
        thread_id = self._selected_id
        if thread_id is None or thread_id not in self._history_hold:
            return
        if self._rendered_thread_id != thread_id or self._modal_depth:
            return
        view = self.query_one("#conversation", ConversationView)
        if view.is_pinned:
            return
        new_y = max(0, view.scroll_y + delta)
        if new_y != view.scroll_y:
            self._history_scroll_adjustment = True
            try:
                # Stop a running scroll animation: its absolute target is
                # stale after the insertion.  Shift BOTH scroll_y and
                # scroll_target_y by delta: wheel scrolling computes its
                # next position from scroll_target_y, so a stale target
                # would yank the view back on the next wheel event.
                view.app.animator.force_stop_animation(view, "scroll_y")
                view.scroll_target_y = max(0, view.scroll_target_y + delta)
                view.scroll_y = new_y
            finally:
                self._history_scroll_adjustment = False

    def _capture_history_hold(self, thread_id: str) -> None:
        """Capture the top-visible widget and its row, right before render.

        Called at render time (not at request start) so scrolling during
        loading is respected: whatever is at the top when the new messages
        are rendered is what stays at the top.
        """
        view = self.query_one("#conversation", ConversationView)
        if view.is_pinned:
            self._history_hold.pop(thread_id, None)
            return
        scroll_y = view.scroll_offset.y
        best_key: tuple[str, str, int] | None = None
        best_y = 0
        best_offset = 0
        for key, widget in self._message_widgets.items():
            region = self._view_region(widget)
            if region.y + region.height <= scroll_y:
                continue
            if best_key is None or region.y < best_y:
                best_key = key
                best_y = region.y
                best_offset = region.y - scroll_y
        if best_key is not None:
            self._history_hold[thread_id] = (best_key, best_offset)
        else:
            self._history_hold.pop(thread_id, None)

    def _apply_history_hold(self, thread_id: str) -> None:
        """Scroll so the held widget returns to its captured screen row."""
        if self._shutting_down or self._modal_depth:
            return
        if self._rendered_thread_id != thread_id or thread_id != self._selected_id:
            return
        hold = self._history_hold.get(thread_id)
        if hold is None:
            return
        view = self.query_one("#conversation", ConversationView)
        if view.is_pinned:
            self._history_hold.pop(thread_id, None)
            return
        widget_key, row_offset = hold
        widget = self._message_widgets.get(widget_key)
        if widget is None:
            # The held widget is gone; drop the hold rather than guess.
            self._history_hold.pop(thread_id, None)
            return
        target_y = max(0, self._view_region(widget).y - row_offset)
        current_y = view.scroll_offset.y
        if current_y != target_y:
            self._history_scroll_adjustment = True
            try:
                view.scroll_to(
                    y=target_y, animate=False, immediate=True,
                    release_anchor=False, force=True,
                )
            finally:
                self._history_scroll_adjustment = False
            # The compositor map can lag a layout pass; keep re-applying
            # after each refresh while the scroll is still moving so the
            # hold converges once the map catches up.
            if view.scroll_offset.y != current_y:
                self.call_after_refresh(self._apply_history_hold, thread_id)

    async def _load_older_messages(self, thread_id: str, generation: int) -> None:
        """Worker: call load_history, then refresh messages if loaded."""
        try:
            result: HistoryResult | None = None
            error: Exception | None = None
            try:
                async with self._backend_lock:
                    if (
                        self._shutting_down
                        or generation != self._history_generation
                        or thread_id != self._selected_id
                    ):
                        return
                    await self._ensure_started_locked()
                    result = await self.backend.load_history(thread_id)
            except Exception as exc:
                error = exc

            if (
                self._shutting_down
                or generation != self._history_generation
                or thread_id != self._selected_id
            ):
                return

            if error is not None:
                self._history_error[thread_id] = "Could not load older messages"
                self._history_gesture_failed = True
                self._update_history_status()
                return

            assert result is not None
            await self._handle_history_result(thread_id, result, generation)
        finally:
            # Only clear the loading flag if this worker still owns it;
            # a newer request for the same chat may have started meanwhile.
            if generation == self._history_generation:
                self._history_loading.discard(thread_id)
                self._update_history_status()

    async def _handle_history_result(
        self, thread_id: str, result: HistoryResult, generation: int
    ) -> None:
        """Process a load_history response.

        Sets _history_gesture_failed for any result that is not a success
        with added > 0, so the same continuous gesture cannot retry.  A
        pin_required received while near-top (not at y <= 0) is deferred:
        the dialog opens only on a new user request at the actual top.
        """
        if result.status == "end":
            self._history_exhausted.add(thread_id)
            self._history_gesture_failed = True
            self._update_history_status()
            return
        if result.status == "unavailable":
            reason = result.reason or "Older messages are unavailable"
            self._history_error[thread_id] = reason
            self._history_gesture_failed = True
            self._update_history_status()
            return
        if result.status == "pin_required":
            if not self._history_request_at_top:
                # Near-top (y > 0): do not interrupt; remember and open
                # the dialog only on a new request at the actual top.
                self._history_pin_deferred = True
                self._history_gesture_failed = True
                self._update_history_status()
                return
            self._update_history_status()
            await self._show_pin_dialog(thread_id, generation)
            return
        if result.status == "restore_pending":
            await self._handle_restore_pending(thread_id, generation)
            return
        # status == "loaded"
        if result.added == 0:
            self._history_error[thread_id] = "No new messages yet"
            self._history_gesture_failed = True
            self._update_history_status()
            return
        # Success with added > 0: the same spin may load the next page.
        self._history_gesture_failed = False
        self._history_pin_deferred = False
        # Fetch the updated message list and re-render with place kept.
        await self._refresh_after_history(thread_id, generation)

    async def _refresh_after_history(self, thread_id: str, generation: int) -> None:
        """Re-fetch messages after history loaded and re-render in place."""
        messages: list[Message] | None = None
        error: Exception | None = None
        try:
            async with self._backend_lock:
                if (
                    self._shutting_down
                    or generation != self._history_generation
                    or thread_id != self._selected_id
                ):
                    return
                messages = await self.backend.messages(thread_id)
        except Exception as exc:
            error = exc

        if (
            self._shutting_down
            or generation != self._history_generation
            or thread_id != self._selected_id
        ):
            return
        if error is not None:
            self._history_error[thread_id] = "Could not refresh messages"
            self._history_gesture_failed = True
            self._update_history_status()
            return
        self._history_error.pop(thread_id, None)
        # Capture the hold NOW (at render time), so scrolling during the
        # load is respected, then render and apply the hold after layout.
        self._capture_history_hold(thread_id)
        self._render_messages(
            thread_id, list(messages or []), preserve_scroll=True,
        )
        self.call_after_refresh(self._apply_history_hold, thread_id)
        self._update_history_status()

    async def _show_pin_dialog(self, thread_id: str, generation: int) -> None:
        """Show the PIN dialog; on success continue the history request once."""
        if (
            self._shutting_down
            or self._modal_depth
            or thread_id != self._selected_id
        ):
            return

        async def on_submit(pin: str) -> RestoreResult:
            # The PIN exists only in this call frame; never log or store it.
            try:
                async with self._backend_lock:
                    if self._shutting_down:
                        return RestoreResult(
                            status="unavailable",
                            reason="The app is shutting down.",
                        )
                    await self._ensure_started_locked()
                    result = await self.backend.restore_history(pin)
                    return result
            except Exception:
                return RestoreResult(
                    status="unavailable",
                    reason="It is unknown whether the attempt counted; check Messenger before retrying.",
                )
            finally:
                pin = ""

        await self._push_modal(
            PinDialog(on_submit),
            thread_id,
            lambda success: self._pin_dialog_closed(thread_id, generation, success),
        )

    async def _pin_dialog_closed(
        self, thread_id: str, generation: int, result: str | None
    ) -> None:
        """After the PIN dialog closes, continue history once on success."""
        if result != "success":
            # Cancelled or failed: the same gesture must not retry.
            self._history_gesture_failed = True
            self._update_history_status()
            return
        if (
            self._shutting_down
            or generation != self._history_generation
            or thread_id != self._selected_id
        ):
            return
        # Restore succeeded: continue the original history request once.
        self._history_loading.add(thread_id)
        self._history_generation += 1
        generation = self._history_generation
        self._update_history_status()
        self.run_worker(
            self._load_older_messages(thread_id, generation),
            name="m-tui-history",
            exclusive=False,
            exit_on_error=False,
        )

    async def _handle_restore_pending(self, thread_id: str, generation: int) -> None:
        """history returned restore_pending: call restore without a PIN once."""
        self._history_loading.add(thread_id)
        self._update_history_status()
        status = self.query_one("#history-status", Static)
        self._update_static_text(
            status, Text("Finishing setup…", style="#5eead4")
        )
        try:
            result: RestoreResult | None = None
            error: Exception | None = None
            try:
                async with self._backend_lock:
                    if (
                        self._shutting_down
                        or generation != self._history_generation
                        or thread_id != self._selected_id
                    ):
                        return
                    await self._ensure_started_locked()
                    result = await self.backend.restore_history()
            except Exception as exc:
                error = exc

            if (
                self._shutting_down
                or generation != self._history_generation
                or thread_id != self._selected_id
            ):
                return

            if error is not None:
                self._history_error[thread_id] = "Setup could not be finished"
                self._history_gesture_failed = True
                self._update_history_status()
                return

            assert result is not None
            if result.status in {"done", "already_done"}:
                # Continue the history request once.
                self._history_generation += 1
                new_generation = self._history_generation
                self.run_worker(
                    self._load_older_messages(thread_id, new_generation),
                    name="m-tui-history",
                    exclusive=False,
                    exit_on_error=False,
                )
                return
            reason = result.reason or "Setup could not be finished"
            self._history_error[thread_id] = reason
            self._history_gesture_failed = True
            self._update_history_status()
        finally:
            if generation == self._history_generation:
                self._history_loading.discard(thread_id)
                self._update_history_status()

    async def _open_conversation(self, thread_id: str) -> None:
        if self._shutting_down:
            return
        composer = self.query_one("#composer", Input)
        if self._selected_id == thread_id:
            if self._message_cursor_id is not None:
                self._exit_message_selection()
            elif not self._sending and not self._transferring and not self._modal_depth:
                composer.focus()
            return

        self._stop_inline()
        self._stop_audio(restore=False)
        self._save_draft()
        self._clear_reply_target()
        self._clear_message_selection()
        self._modal_generation += 1
        previous_id = self._selected_id
        self._reset_media_culling(previous_id)
        # The closed chat's widgets and photos must become collectable:
        # unfreeze the GC heap, mark it dirty for the next idle collect,
        # and return freed memory to the OS.
        gc_tune.on_chat_switch()
        self._gc_mark_dirty()
        self._schedule_malloc_trim()
        self._selected_id = str(thread_id)
        self._highlighted_id = str(thread_id)
        self._message_generation += 1
        generation = self._message_generation
        self._media_queue.clear()
        self._media_queue_thread = None
        # Reset per-chat history state; invalidate any in-flight request for
        # the previous chat so its late response cannot touch the new chat.
        self._history_generation += 1
        if previous_id is not None:
            self._history_loading.discard(previous_id)
            self._history_hold.pop(previous_id, None)
        self._history_hold.pop(thread_id, None)
        # Reset infinite-scroll gesture state for the new chat.
        self._history_gesture_failed = False
        self._history_pin_deferred = False
        self._history_request_at_top = True
        self._set_chat_chrome()
        self._set_composer_value(self._drafts.get(self._selected_id, ""))
        self._render_loading()
        self._set_status(
            f"Opening {self._title_for(self._selected_id)}...",
            tone="busy", priority=1, force=True,
        )
        if self._sending or self._transferring:
            self._focus_composer_when_idle = True
        elif not self._modal_depth:
            composer.focus()
        await self._load_messages(self._selected_id, generation=generation)

    async def _send_current(self) -> None:
        if self._shutting_down or self._modal_depth:
            return
        if self._transferring:
            self._set_status(
                "A transfer is already in progress; your draft is safe.",
                tone="busy", priority=1, force=True,
            )
            return
        if self._sending:
            self._set_status(
                "A send is already in progress; your draft is safe.",
                tone="busy", priority=1, force=True,
            )
            return
        thread_id = self._selected_id
        composer = self.query_one("#composer", Input)
        if thread_id is None:
            self._set_status(
                "Open a conversation before sending.",
                tone="error", priority=2, force=True,
            )
            return
        text = composer.value
        if not text.strip():
            self._set_status(
                "Type a message before pressing Enter.",
                tone="busy", priority=1, force=True,
            )
            return

        reply_target = self._reply_target
        if reply_target is not None and reply_target[0] != thread_id:
            self._clear_reply_target()
            reply_target = None
        self._save_draft()
        self._send_generation += 1
        send_generation = self._send_generation
        self._sending = True
        composer.disabled = True
        self._set_status(
            "Sending reply... composer locked to prevent duplicate sends."
            if reply_target is not None
            else "Sending... composer locked to prevent duplicate sends.",
            tone="busy", priority=1, force=True,
        )
        error: Exception | None = None
        try:
            try:
                async with self._backend_lock:
                    if self._shutting_down:
                        return
                    await self._ensure_started_locked()
                    if reply_target is None:
                        await self.backend.send(thread_id, text)
                    else:
                        await self.backend.reply(thread_id, reply_target[1], text)
            except Exception as exc:
                error = exc

            if self._shutting_down:
                return
            if error is not None:
                if self._drafts.get(thread_id) in (None, "", text):
                    self._drafts[thread_id] = text
                if self._selected_id == thread_id and not composer.value:
                    self._set_composer_value(text)
                action = "Reply" if reply_target is not None else "Send"
                self._set_status(
                    f"{action} failed: {self._exception_text(error)}. Draft kept; press Enter to retry.",
                    tone="error", priority=2, force=True,
                )
                return

            if reply_target is not None and self._reply_target == reply_target:
                self._clear_reply_target()
            if self._drafts.get(thread_id) == text:
                self._drafts.pop(thread_id, None)
            if self._selected_id == thread_id and composer.value == text:
                self._set_composer_value("")
                self._drafts.pop(thread_id, None)
            await self._refresh_conversations()
            if self._selected_id == thread_id and not self._shutting_down:
                await self._load_messages(thread_id)
            self._set_status(
                "Reply sent." if reply_target is not None else "Message sent.",
                tone="ok", priority=2, force=True,
            )
        finally:
            if send_generation == self._send_generation:
                self._sending = False
                if self._ui_ready and not self._shutting_down:
                    composer.disabled = self._transferring or self._selected_id is None
                    if not self._modal_depth and (
                        self._focus_composer_when_idle and self._selected_id is not None
                        or self._selected_id == thread_id
                    ):
                        composer.focus()
                    self._focus_composer_when_idle = False

    async def _refresh_all(self, *, manual: bool = False) -> None:
        refreshed = await self._refresh_conversations(manual=manual)
        if not refreshed or self._shutting_down or self._modal_depth:
            return
        thread_id = self._selected_id
        if thread_id is not None:
            await self._load_messages(thread_id, preserve_scroll=not manual)

    def _refresh_tick(self) -> None:
        if (
            self._shutting_down
            or self._auto_refresh_running
            or self._first_refresh_running
            or self._modal_depth
            or self._sending
            or self._transferring
        ):
            return
        self._auto_refresh_running = True
        self.run_worker(
            self._run_auto_refresh(),
            name="m-tui-auto-refresh", exclusive=False, exit_on_error=False,
        )

    async def _run_auto_refresh(self) -> None:
        try:
            await self._refresh_all()
        finally:
            self._auto_refresh_running = False

    def _action_thread(self, action: str) -> str | None:
        if self._shutting_down or self._modal_depth:
            return None
        thread_id = self._selected_id
        if thread_id is None:
            self._set_status(
                f"Open a conversation before using {action}.",
                tone="error", priority=2, force=True,
            )
            return None
        if self._sending or self._transferring:
            self._set_status(
                "A send or transfer is already in progress; your draft is safe.",
                tone="busy", priority=1, force=True,
            )
            return None
        return thread_id

    def _restore_composer_focus(self, thread_id: str) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._sending
            or self._transferring
            or self._selected_id != thread_id
        ):
            return
        self.query_one("#composer", Input).focus()

    async def _push_modal(
        self,
        screen: ModalScreen[str | None],
        thread_id: str,
        callback: Callable[[str | None], Awaitable[None]],
    ) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._selected_id != thread_id
        ):
            return
        self._save_draft()
        player = self._inline_player
        self._inline_resume_after_modal = player is not None and not player.paused
        if player is not None:
            player.pause()
        self._modal_generation += 1
        generation = self._modal_generation
        self._modal_depth += 1

        async def closed(result: str | None) -> None:
            self._modal_depth = max(0, self._modal_depth - 1)
            if self._shutting_down:
                return
            if generation == self._modal_generation and self._selected_id == thread_id:
                await callback(result)
            if (
                not self._shutting_down
                and not self._modal_depth
                and not self._loading_messages
                and self._selected_id is not None
                and self._rendered_thread_id != self._selected_id
            ):
                await self._load_messages(self._selected_id, preserve_scroll=True)
            if (
                not self._shutting_down
                and not self._modal_depth
                and self._selected_id is not None
                and self.focused is None
            ):
                if self._message_cursor_id is not None:
                    self.query_one("#conversation", ConversationView).focus()
                else:
                    self.query_one("#composer", Input).focus()
            pending_resize = self._inline_pending_resize
            self._inline_pending_resize = None
            if (
                not self._shutting_down
                and not self._modal_depth
                and pending_resize is not None
            ):
                self._inline_resume_after_modal = False
                self._restart_inline_after_resize(*pending_resize)
            elif (
                not self._shutting_down
                and not self._modal_depth
                and self._inline_resume_after_modal
            ):
                player = self._inline_player
                if player is not None and player.thread_id == thread_id:
                    player.resume()
            self._inline_resume_after_modal = False
            # Resume a paused media queue when the modal closes.
            self._resume_media_queue()
            self._schedule_media_cull()

        await self.push_screen(screen, closed)

    async def action_emoji(self) -> None:
        thread_id = self._action_thread("F2 emoji")
        if thread_id is None:
            return
        composer = self.query_one("#composer", Input)
        cursor_position = composer.cursor_position
        await self._push_modal(
            EmojiPicker(), thread_id,
            lambda result: self._emoji_closed(thread_id, cursor_position, result),
        )

    async def _emoji_closed(
        self, thread_id: str, cursor_position: int, result: str | None,
    ) -> None:
        composer = self.query_one("#composer", Input)
        if result is None:
            self._set_status("Emoji cancelled; draft kept.", tone="info", priority=2, force=True)
        else:
            composer.cursor_position = min(cursor_position, len(composer.value))
            composer.insert_text_at_cursor(result)
            self._save_draft()
            self._set_status(
                "Emoji inserted at the cursor; draft preserved.",
                tone="ok", priority=2, force=True,
            )
        self.call_after_refresh(self._restore_composer_focus, thread_id)

    async def _begin_reply(self) -> None:
        captured = self._action_message("reply")
        if captured is None:
            return
        thread_id, message_id, message = captured
        preview = message.text
        if not preview or _is_generated_caption(preview, message.attachment_kind or "file"):
            if message.attachment_id:
                preview = _kind_label(message.attachment_kind or "file")
            else:
                preview = "Unavailable message"
        self._save_draft()
        self._reply_target = (
            thread_id, message_id,
            ReplyTo(sender=str(message.sender), text=preview[:120]),
        )
        self._clear_message_selection()
        self._refresh_message_render()
        self._update_reply_bar()
        self.query_one("#composer", Input).focus()
        self._set_status(
            "Reply target captured. Enter sends the reply; Esc cancels it and keeps the draft.",
            priority=1, force=True,
        )

    async def _begin_reaction(self) -> None:
        captured = self._action_message("reaction")
        if captured is None:
            return
        thread_id, message_id, message = captured
        can_remove = any(reaction.mine for reaction in message.reactions)
        await self._push_modal(
            EmojiPicker(allow_remove=can_remove), thread_id,
            lambda result: self._reaction_closed(thread_id, message_id, result),
        )

    async def _reaction_closed(
        self, thread_id: str, message_id: str, result: str | None,
    ) -> None:
        if result is None:
            self._set_status("Reaction cancelled; draft preserved.", priority=2, force=True)
            self.call_after_refresh(self._restore_action_focus, thread_id, message_id)
            return
        await self._perform_message_action(thread_id, message_id, "react", result)

    async def _begin_unsend(self) -> None:
        captured = self._action_message("unsend")
        if captured is None:
            return
        thread_id, message_id, message = captured
        if not message.from_me and message.sender != "You":
            self._set_status(
                "Only your own messages can be unsent.",
                tone="error", priority=2, force=True,
            )
            return
        await self._push_modal(
            ConfirmUnsendDialog(message), thread_id,
            lambda result: self._unsend_closed(thread_id, message_id, result),
        )

    async def _unsend_closed(
        self, thread_id: str, message_id: str, result: str | None,
    ) -> None:
        if result != "unsend":
            self._set_status(
                "Unsend cancelled; message and draft preserved.",
                priority=2, force=True,
            )
            self.call_after_refresh(self._restore_action_focus, thread_id, message_id)
            return
        await self._perform_message_action(thread_id, message_id, "unsend")

    async def _perform_message_action(
        self, thread_id: str, message_id: str, operation: str, emoji: str = "",
    ) -> None:
        if operation not in {"react", "unsend"}:
            raise ValueError(f"unknown message action: {operation}")
        if (
            self._shutting_down
            or self._modal_depth
            or self._selected_id != thread_id
            or self._sending
            or self._transferring
        ):
            return
        label = "Reaction" if operation == "react" else "Unsend"
        self._send_generation += 1
        generation = self._send_generation
        self._sending = True
        self._set_chat_chrome()
        self._set_status(
            f"{label} in progress... composer locked to prevent duplicate actions.",
            tone="busy", priority=1, force=True,
        )
        error: Exception | None = None
        try:
            try:
                async with self._backend_lock:
                    if self._shutting_down:
                        return
                    await self._ensure_started_locked()
                    if operation == "react":
                        await self.backend.react(thread_id, message_id, emoji)
                    else:
                        await self.backend.unsend(thread_id, message_id)
            except Exception as exc:
                error = exc

            if self._shutting_down:
                return
            if error is not None:
                self._set_status(
                    f"{label} failed: {self._exception_text(error)}. "
                    "Draft kept; no automatic retry was attempted.",
                    tone="error", priority=2, force=True,
                )
                return

            await self._refresh_conversations()
            if self._selected_id == thread_id and not self._shutting_down:
                await self._load_messages(thread_id, preserve_scroll=True)
            self._set_status(
                "Reaction updated." if operation == "react" else "Message unsent.",
                tone="ok", priority=2, force=True,
            )
        finally:
            if generation == self._send_generation:
                self._sending = False
                if self._ui_ready and not self._shutting_down:
                    self._set_chat_chrome()
                    self.call_after_refresh(self._restore_action_focus, thread_id, message_id)

    async def action_send_image(self) -> None:
        await self._open_upload("image")

    async def action_send_file(self) -> None:
        await self._open_upload("file")

    async def action_image(self) -> None:
        await self.action_send_image()

    async def action_file(self) -> None:
        await self.action_send_file()

    async def _open_upload(self, kind: str) -> None:
        label = "image" if kind == "image" else "file"
        thread_id = self._action_thread(f"F{3 if kind == 'image' else 4} {label}")
        if thread_id is None:
            return
        await self._push_modal(
            TransferDialog(kind, self._title_for(thread_id)), thread_id,
            lambda path: self._upload_closed(thread_id, kind, path),
        )

    async def _upload_closed(self, thread_id: str, kind: str, path: str | None) -> None:
        label = "Image" if kind == "image" else "File"
        if path is None:
            self._set_status(f"{label} send cancelled; draft kept.", priority=2, force=True)
            self.call_after_refresh(self._restore_composer_focus, thread_id)
            return
        await self._send_attachment(thread_id, path, image=kind == "image")

    async def _send_attachment(self, thread_id: str, path: str, *, image: bool) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._selected_id != thread_id
            or self._sending
            or self._transferring
        ):
            return
        label = "Image" if image else "File"
        self._transfer_generation += 1
        generation = self._transfer_generation
        self._transferring = True
        self._set_chat_chrome()
        self._set_status(
            f"Sending {label.lower()}... composer locked to prevent duplicate sends.",
            tone="busy", priority=1, force=True,
        )
        error: Exception | None = None
        try:
            try:
                async with self._backend_lock:
                    if (
                        self._shutting_down
                        or generation != self._transfer_generation
                        or self._selected_id != thread_id
                    ):
                        return
                    await self._ensure_started_locked()
                    await self.backend.send_attachment(thread_id, path, image=image)
            except Exception as exc:
                error = exc

            if (
                self._shutting_down
                or generation != self._transfer_generation
                or self._selected_id != thread_id
            ):
                return
            if error is not None:
                self._set_status(
                    f"{label} send failed: {self._exception_text(error)}. Draft kept.",
                    tone="error", priority=2, force=True,
                )
                return

            await self._refresh_conversations()
            if self._selected_id == thread_id and not self._shutting_down:
                await self._load_messages(thread_id)
            self._set_status(f"{label} sent; draft preserved.", tone="ok", priority=2, force=True)
        finally:
            if generation == self._transfer_generation:
                self._transferring = False
                if self._ui_ready and not self._shutting_down:
                    self._set_chat_chrome()
                    self.call_after_refresh(self._restore_composer_focus, thread_id)

    async def action_save_attachment(self) -> None:
        thread_id = self._action_thread("F5 save")
        if thread_id is None:
            return
        if self._rendered_thread_id != thread_id or self._loading_messages:
            self._set_status(
                "Messages are still loading; try F5 again shortly.",
                tone="busy", priority=1, force=True,
            )
            return
        # With a message selected, F5 saves exactly that message's (or
        # tile's) attachment instead of opening the picker.
        selected_message = self._message_for_cursor()
        if (
            selected_message is not None
            and selected_message.attachment_id
            and not selected_message.unsent
        ):
            entries = self._compute_widget_keys(self._current_messages)
            units = compute_media_groups(entries)
            selected = self._selected_entry(entries, units)
            if selected is not None:
                selected_message = entries[selected[1]][0]
            if selected_message.attachment_id and not selected_message.unsent:
                await self._open_save_destination(
                    thread_id, str(selected_message.attachment_id)
                )
                return
        attachments = [m for m in self._current_messages if m.attachment_id]
        if not attachments:
            self._set_status("No attachments in the current messages.", priority=1, force=True)
            return
        if len(attachments) == 1:
            await self._open_save_destination(thread_id, str(attachments[0].attachment_id))
            return
        await self._push_modal(
            AttachmentPicker(attachments, self._title_for(thread_id)), thread_id,
            lambda result: self._attachment_chosen(thread_id, result),
        )

    async def action_save(self) -> None:
        await self.action_save_attachment()

    async def _attachment_chosen(self, thread_id: str, result: str | None) -> None:
        if result is None:
            self._set_status("Save cancelled; draft kept.", priority=2, force=True)
            self.call_after_refresh(self._restore_composer_focus, thread_id)
            return
        if not any(m.attachment_id == result for m in self._current_messages):
            self._set_status(
                "That attachment is no longer current; refresh and try again.",
                tone="error", priority=2, force=True,
            )
            return
        await self._open_save_destination(thread_id, result)

    async def _open_save_destination(self, thread_id: str, attachment_id: str) -> None:
        message = next(
            (
                m
                for m in self._current_messages
                if str(m.attachment_id) == str(attachment_id)
            ),
            None,
        )
        suggested = (
            safe_file_suggestion(caption_attachment_name(str(message.text)))
            if message is not None
            else None
        )
        await self._push_modal(
            TransferDialog(
                "save", self._title_for(thread_id), suggested_name=suggested
            ),
            thread_id,
            lambda path: self._download_closed(thread_id, attachment_id, path),
        )

    async def _download_closed(self, thread_id: str, attachment_id: str, path: str | None) -> None:
        if path is None:
            self._set_status("Save cancelled; draft kept.", priority=2, force=True)
            self.call_after_refresh(self._restore_composer_focus, thread_id)
            return
        if not any(m.attachment_id == attachment_id for m in self._current_messages):
            self._set_status(
                "That attachment is no longer current; refresh and try again.",
                tone="error", priority=2, force=True,
            )
            return
        await self._download_attachment(thread_id, attachment_id, path)

    async def _download_attachment(self, thread_id: str, attachment_id: str, path: str) -> None:
        if (
            self._shutting_down
            or self._modal_depth
            or self._selected_id != thread_id
            or self._sending
            or self._transferring
        ):
            return
        self._transfer_generation += 1
        generation = self._transfer_generation
        self._transferring = True
        self._set_chat_chrome()
        self._set_status("Saving attachment...", tone="busy", priority=1, force=True)
        error: Exception | None = None
        try:
            try:
                async with self._backend_lock:
                    if (
                        self._shutting_down
                        or generation != self._transfer_generation
                        or self._selected_id != thread_id
                    ):
                        return
                    await self._ensure_started_locked()
                    await self.backend.download(thread_id, attachment_id, path)
            except Exception as exc:
                error = exc

            if (
                self._shutting_down
                or generation != self._transfer_generation
                or self._selected_id != thread_id
            ):
                return
            if error is not None:
                self._set_status(
                    f"Save failed: {self._exception_text(error)}",
                    tone="error", priority=2, force=True,
                )
                return
            self._set_status(f"Attachment saved to {path}", tone="ok", priority=2, force=True)
        finally:
            if generation == self._transfer_generation:
                self._transferring = False
                if self._ui_ready and not self._shutting_down:
                    self._set_chat_chrome()
                    self.call_after_refresh(self._restore_composer_focus, thread_id)

    def action_search(self) -> None:
        if self._shutting_down or self._modal_depth:
            return
        if self._width < self.NARROW_WIDTH and self._selected_id is not None:
            self._clear_message_selection()
            self._clear_reply_target()
            self.action_back()
        self._set_status(
            "Search conversations; Enter opens the first match.",
            priority=1, force=True,
        )
        self.query_one("#search", Input).focus()

    def action_back(self) -> None:
        if self._shutting_down or self._modal_depth:
            return
        if self._audio_player is not None:
            self._stop_audio()
            return
        if self._inline_player is not None:
            self._stop_inline()
            return
        if self._message_cursor_id is not None:
            self._exit_message_selection()
            return
        if self._reply_target is not None:
            self._save_draft()
            self._clear_reply_target()
            if self._selected_id is not None:
                self.query_one("#composer", Input).focus()
            self._set_status("Reply cancelled; draft preserved.", priority=2, force=True)
            return
        if self._selected_id is not None:
            self._save_draft()
            self._clear_reply_target()
            self._clear_message_selection()
            self._modal_generation += 1
            self._reset_media_culling(self._selected_id)
            self._selected_id = None
            self._message_generation += 1
            self._history_generation += 1
            self._media_queue.clear()
            self._media_queue_thread = None
            self._history_gesture_failed = False
            self._history_pin_deferred = False
            self._set_composer_value("")
            self._render_welcome()
            self._set_chat_chrome()
            self._set_status("Inbox. Enter opens a chat; / searches.", priority=1, force=True)
            self.query_one("#inbox", ListView).focus()
            return
        search = self.query_one("#search", Input)
        if search.value:
            search.value = ""
        self.query_one("#inbox", ListView).focus()

    async def action_refresh(self) -> None:
        if self._first_refresh_running:
            self._set_status(
                "Still connecting; the first refresh is already running.",
                tone="busy", priority=1, force=True,
            )
            return
        await self._refresh_all(manual=True)

    async def on_list_view_selected(self, event: ListView.Selected) -> None:
        if event.list_view.id != "inbox":
            return
        item = event.item
        if not isinstance(item, ConversationItem):
            return
        if item.conversation_id not in {
            str(c.id) for c in self._visible_conversations
        }:
            return
        await self._open_conversation(item.conversation_id)

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        if event.list_view.id != "inbox":
            return
        if isinstance(event.item, ConversationItem):
            self._highlighted_id = event.item.conversation_id

    async def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "search":
            await self._rebuild_inbox()
            return
        if event.input.id != "composer":
            return
        if (
            self._pending_composer_values
            and event.value == self._pending_composer_values[0]
        ):
            self._pending_composer_values.pop(0)
            return
        composer = self.query_one("#composer", Input)
        if event.value != composer.value or self._selected_id is None:
            return
        if event.value:
            self._drafts[self._selected_id] = event.value
        else:
            self._drafts.pop(self._selected_id, None)

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "search":
            filtered = self._filtered_conversations()
            if not filtered:
                self._set_status(
                    "No conversation matches. Edit the search or press Ctrl+r.",
                    tone="error", priority=2, force=True,
                )
                return
            await self._open_conversation(str(filtered[0].id))
            return
        if event.input.id == "composer":
            await self._send_current()


__all__ = ["MessengerApp", "ConversationView", "MessageWidget"]
