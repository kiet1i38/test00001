from __future__ import annotations

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.geometry import Size
from textual.widgets import Static

from m_tui import view_once as view_once_flow
from m_tui.inline_video import InlineVideoWidget
from m_tui.media_group import TILE_DEFAULT_WIDTH, TILE_HEIGHT, _is_generated_caption
from m_tui.message_times import MessageTiming, sender_line
from m_tui.models import Message
from m_tui.rendering.labels import _display_emoji
from m_tui.rendering.terminal_images import _cleanup_image_widget
from m_tui.reply_text import quote_text, reply_quote_rows
from m_tui.reply_thumb import ReplyThumbHost, ReplyThumbSpec
from m_tui.seek_bar import PauseToggled, SeekBar, SeekRequested
from m_tui.ui.widgets.image import ImageWidget


class MessageWidget(Vertical, ReplyThumbHost):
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
        reply_thumb: ReplyThumbSpec | None = None,
        reply_text: str | None = None,
        timing: MessageTiming | None = None,
    ) -> None:
        super().__init__(classes="message-widget")
        self.message = message
        self.widget_key = widget_key
        self.message_id = widget_key[0]
        self.attachment_id = widget_key[1]
        self._selected = selected
        self._album_index = album_index
        self._album_size = album_size
        self._timing = MessageTiming() if timing is None else timing
        self._media_text = media_text
        self._media_image = media_image
        self._media_kind = media_kind
        self._media_cell_size = media_cell_size
        self._tile_mode = tile_mode
        self._image_widget: ImageWidget | None = None
        self._inline_widget: InlineVideoWidget | None = None
        self._hint_widget: Static | None = None
        self._seek_bar: SeekBar | None = None
        self._media_placeholder: ImageWidget | None = None
        # Tiles never show a reply quote, so they never get a thumbnail.
        self._reply_thumb = None if tile_mode else reply_thumb
        self._reply_thumb_strip = None
        self._reply_text = reply_text
        if tile_mode:
            self.add_class("-tile")
            self.set_class(selected, "-tile-selected")
        else:
            self.set_class(selected, "-selected")
            self.set_class(not self._timing.show_sender, "-continuation")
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

    def _quote_text(self) -> str:
        """The quote text to show: the app's ready text, else a local fallback."""
        if self._reply_text is not None:
            return self._reply_text
        reply_to = self.message.reply_to
        if reply_to is None:
            return ""
        sender = str(reply_to.sender)
        rows = reply_quote_rows(str(reply_to.text), sender=sender)
        return quote_text("Reply to", sender, rows)

    def set_reply_quote(self, text: str) -> None:
        """Show the current quote text, updating the row only when different.

        The quote can change while the message itself does not: the quoted
        target loads later, or is unsent later.  Separate from update() so
        the early return there still refreshes it.
        """
        self._reply_text = text
        for child in self.children:
            if not child.has_class("reply-quote"):
                continue
            content = child.content
            current = content.plain if hasattr(content, "plain") else str(content)
            if current != text:
                child.update(Text(text, style="#86aeb2"))
            return

    def on_mount(self) -> None:
        handler = getattr(self.app, "_gc_note_widget_churn", None)
        if handler is not None:
            handler(1)
        sync_seek = getattr(self.app, "_sync_message_seek_bar", None)
        if sync_seek is not None:
            sync_seek(self)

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
        self._seek_bar = None
        self._image_widget = None
        self._media_placeholder = None
        # Recomposing must not blank the pictures of a visible row.
        previous_strip = self._reply_thumb_strip
        self._reply_thumb_strip = None
        if self._timing.date_separator:
            yield self._date_separator_row()
        if message.reply_to is not None:
            yield Static(
                Text(self._quote_text(), style="#86aeb2"),
                classes="reply-quote",
                markup=False,
            )
            if self._reply_thumb is not None:
                strip = self._build_reply_thumb_strip()
                if previous_strip is not None:
                    strip.set_images(previous_strip._images)
                yield strip
        yield Static(self._line_text(message), classes="message-line", markup=False)
        if (
            self._media_image is not None
            or self._inline_widget is not None
            or self._media_cell_size is not None
        ) and self._media_kind in {"image", "gif", "video"}:
            if self._inline_widget is not None:
                yield self._inline_widget
            else:
                placeholder_text = (
                    "" if self._media_image is not None else self._media_placeholder_text()
                )
                slot = ImageWidget(
                    self._media_image,
                    classes="message-media media-cull-placeholder",
                    placeholder_text=placeholder_text,
                )
                if self._media_cell_size is not None:
                    slot.styles.width = self._media_cell_size[0]
                    slot.styles.height = self._media_cell_size[1]
                    slot._cell_box = self._media_cell_size
                if self._media_image is not None:
                    self._image_widget = slot
                else:
                    self._media_placeholder = slot
                yield slot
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

    def _line_text(self, message: Message) -> Text:
        """One row's own clock, plus the sender name on the first row of a run."""
        line = sender_line(
            message,
            show_sender=self._timing.show_sender,
            time_text=self._timing.time_text,
        )
        if message.unsent:
            if len(line):
                line.append("  ")
            line.append("Message unsent", style="dim #86aeb2")
            return line
        text = view_once_flow.display_text(message)
        kind = message.attachment_kind or "file"
        # Hide generated captions for image/video; the media speaks for itself.
        if message.attachment_id and _is_generated_caption(text, kind):
            text = ""
        if text:
            if len(line):
                line.append("  ")
            line.append(text)
        return line

    def _date_separator_text(self) -> Text:
        return Text(self._timing.date_separator, style="dim #86aeb2")

    def _date_separator_row(self) -> Static:
        """The one-row day separator that opens a new day."""
        return Static(
            self._date_separator_text(),
            classes="date-separator",
            markup=False,
        )

    def _compose_tile(self) -> ComposeResult:
        """Tile mode: media box, optional play hint and reactions under it.

        No sender line (the group shows one), no album indicator (the group
        shows one counter line).  The media box always has an explicit size
        supplied by the group; a missing picture shows its loading/failed
        text wrapped inside the box.
        """
        message = self.message
        self._hint_widget = None
        self._seek_bar = None
        self._image_widget = None
        self._media_placeholder = None
        box = self._media_cell_size or (TILE_DEFAULT_WIDTH, TILE_HEIGHT)
        if self._inline_widget is not None:
            yield self._inline_widget
        else:
            placeholder_text = (
                "" if self._media_image is not None else self._media_placeholder_text()
            )
            slot = ImageWidget(
                self._media_image,
                classes="message-media media-cull-placeholder",
                placeholder_text=placeholder_text,
            )
            slot.styles.width = box[0]
            slot.styles.height = box[1]
            slot._cell_box = box
            if self._media_image is not None:
                self._image_widget = slot
            else:
                self._media_placeholder = slot
            yield slot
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
            reactions = Static(self._reactions_text(message), classes="reactions", markup=False)
            reactions.styles.width = box[0]
            reactions.styles.height = 1
            yield reactions

    def _media_placeholder_text(self) -> str:
        """Short state text inside the reserved box, not a new height row."""
        text = self._media_text or ""
        if self._media_kind == "image":
            return text or "Loading photo..."
        if self._media_kind not in {"gif", "video"}:
            return text
        lower = text.casefold()
        if "failed" in lower:
            return "Press o to retry."
        if "not downloaded" in lower:
            return "Press o to fetch."
        if "loading" in lower:
            return text
        if text:
            return "Loading poster..."
        return "Loading video..."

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

    @property
    def _seek_bar_visible(self) -> bool:
        return self._seek_bar is not None and self._seek_bar.display

    def _sync_seek_bar(self) -> None:
        handler = getattr(self.app, "_sync_message_seek_bar", None)
        if handler is not None:
            handler(self)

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
        timing: MessageTiming | None = None,
    ) -> bool:
        """Update in place. Returns True if a recompose is needed.

        Selection-only changes toggle the class without recomposing.
        Text/reaction changes update Static widgets in place without
        remounting the image widget.  ``timing`` None keeps the current
        sender/time/day rows, which is what tile updates rely on.
        """
        timing = self._timing if timing is None else timing
        # Selection-only change: just toggle the class, no recompose.
        if (
            message == self.message
            and media_text == self._media_text
            and media_image is self._media_image
            and media_kind == self._media_kind
            and media_cell_size == self._media_cell_size
            and album_index == self._album_index
            and album_size == self._album_size
            and timing == self._timing
        ):
            if selected != self._selected:
                self._selected = selected
                self._apply_selected_class(selected)
            self._sync_seek_bar()
            return False

        old_message = self.message
        old_media_kind = self._media_kind
        old_media_cell_size = self._media_cell_size
        old_album_size = self._album_size
        old_timing = self._timing

        self.message = message
        self._selected = selected
        self._album_index = album_index
        self._album_size = album_size
        self._media_text = media_text
        self._media_image = media_image
        self._media_kind = media_kind
        self._media_cell_size = media_cell_size
        self._timing = timing
        self._apply_selected_class(selected)
        self.set_class(album_size > 1, "-album")
        if not self._tile_mode:
            self.set_class(not timing.show_sender, "-continuation")
        timing_changed = timing != old_timing

        structure_changed = (
            (bool(old_message.reactions) != bool(message.reactions))
            or ((old_message.reply_to is None) != (message.reply_to is None))
            or (old_album_size != album_size)
            or ((old_message.unsent) != (message.unsent))
        )
        if media_kind == old_media_kind and not structure_changed and self._inline_widget is None:
            self._update_text_in_place(old_message, message)
            self._update_media_slot(
                media_image,
                media_cell_size,
                resize=old_media_cell_size != media_cell_size,
            )
            if timing_changed:
                self._refresh_timing_rows()
            self._sync_seek_bar()
            return False

        # An active player must survive reaction/reply/album changes.  Update
        # the surrounding text and optional rows without recomposing the row.
        if self._inline_widget is not None or self._seek_bar_visible:
            self._update_text_in_place(old_message, message)
            self._ensure_optional_rows(message)
            if timing_changed:
                self._refresh_timing_rows()
            self._sync_seek_bar()
            return False

        # Media or structure changed: full recompose.
        self.refresh(recompose=True)
        self.call_after_refresh(self._sync_seek_bar)
        return True

    def _update_media_slot(
        self,
        media_image: object | None,
        cell_size: tuple[int, int] | None,
        *,
        resize: bool,
    ) -> None:
        """Repaint or resize the existing slot; never recompose its row."""
        if self._media_kind not in {"image", "gif", "video"} or cell_size is None:
            return
        slot = self._image_widget or self._media_placeholder
        if slot is None:
            return
        placeholder = "" if media_image is not None else self._media_placeholder_text()
        if slot._image is not media_image:
            slot.set_media(media_image, placeholder_text=placeholder)
        else:
            slot.set_placeholder_text(placeholder)
        if media_image is not None:
            self._image_widget = slot
            self._media_placeholder = None
        else:
            self._image_widget = None
            self._media_placeholder = slot
        if resize or getattr(slot, "_cell_box", None) != cell_size:
            slot.styles.width = cell_size[0]
            slot.styles.height = cell_size[1]
            slot._cell_box = cell_size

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
                reactions = Static(self._reactions_text(message), classes="reactions", markup=False)
                box = self._media_cell_size or (TILE_DEFAULT_WIDTH, TILE_HEIGHT)
                reactions.styles.width = box[0]
                reactions.styles.height = 1
                self.mount(reactions)
            return
        if message.reply_to is not None and not any(
            child.has_class("reply-quote") for child in self.children
        ):
            quote = Static(
                Text(self._quote_text(), style="#86aeb2"),
                classes="reply-quote",
                markup=False,
            )
            line = next(
                (child for child in self.children if child.has_class("message-line")),
                None,
            )
            self.mount(quote, before=line if line is not None else 0)
        self._ensure_reply_thumb_strip()
        if (
            message.reactions
            and not message.unsent
            and not any(child.has_class("reactions") for child in self.children)
        ):
            reaction_line = Text("Reactions: ", style="#86aeb2")
            for position, reaction in enumerate(message.reactions):
                if position:
                    reaction_line.append("  ")
                label = f"{_display_emoji(reaction.emoji)} {reaction.count}"
                if reaction.mine:
                    label += " (you)"
                reaction_line.append(label, style="#5eead4" if reaction.mine else "#d7e6e8")
            self.mount(Static(reaction_line, classes="reactions", markup=False))
        if self._album_size > 1 and not any(
            child.has_class("album-indicator") for child in self.children
        ):
            self.mount(
                Static(
                    Text(
                        f"[{self._album_index + 1}/{self._album_size}]",
                        style="#527a80",
                    ),
                    classes="album-indicator",
                    markup=False,
                )
            )

    def _refresh_timing_rows(self) -> None:
        """Rebuild the sender/time line and add, update or drop the day row."""
        if self._tile_mode:
            return
        line_widget = None
        separator = None
        for child in self.children:
            if child.has_class("message-line"):
                line_widget = child
            elif child.has_class("date-separator"):
                separator = child
        if line_widget is not None:
            line = self._line_text(self.message)
            current = line_widget.content
            plain = current.plain if isinstance(current, Text) else str(current)
            if plain != line.plain:
                line_widget.update(line)
        if not self._timing.date_separator:
            if separator is not None:
                separator.remove()
            return
        if separator is not None:
            if separator.content != self._date_separator_text():
                separator.update(self._date_separator_text())
            return
        row = self._date_separator_row()
        if line_widget is not None:
            self.mount(row, before=line_widget)
        else:
            self.mount(row)

    def _update_text_in_place(self, old: Message, new: Message) -> None:
        """Update Static children without remounting the image widget."""
        if old == new:
            # Media state can change while the message itself is identical.
            # Repaint only its fixed-height hint; rebuilding an unchanged
            # sender/reaction row would request a needless screen layout.
            hint = self._hint_widget
            if hint is not None:
                text = self._media_text or ""
                content = hint.content
                current = content.plain if hasattr(content, "plain") else str(content)
                if current != text:
                    hint.update(Text(text, style="#86aeb2"), layout=False)
                hint.display = bool(text) and not self._seek_bar_visible
            return
        for child in self.children:
            if not isinstance(child, Static):
                continue
            if child.has_class("message-line"):
                child.update(self._line_text(new))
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
                    self.set_reply_quote(self._quote_text())
                    child.display = True
                else:
                    child.display = False
            elif child.has_class("media-hint"):
                if self._media_text:
                    child.update(Text(self._media_text, style="#86aeb2"))
                    child.display = not self._seek_bar_visible
                else:
                    child.display = False
            elif child.has_class("album-indicator"):
                if self._album_size > 1:
                    child.update(
                        Text(
                            f"[{self._album_index + 1}/{self._album_size}]",
                            style="#527a80",
                        )
                    )
                    child.display = True
                else:
                    child.display = False

    @staticmethod
    def _cleanup_stock_image(widget: ImageWidget | None) -> None:
        _cleanup_image_widget(widget)

    def show_seek_bar(
        self,
        position: float,
        duration: float,
        playing: bool,
        *,
        label: str = "",
    ) -> None:
        """Show the one-row seek bar in place of the existing text hint."""
        bar = self._seek_bar
        hint = self._hint_widget
        if bar is None:
            bar = SeekBar(label)
            bar.add_class("media-seek")
            self._seek_bar = bar
            if hint is not None and hint.parent is self:
                self.mount(bar, before=hint)
            else:
                anchor = next(
                    (
                        child
                        for child in self.children
                        if child.has_class("reactions") or child.has_class("album-indicator")
                    ),
                    None,
                )
                self.mount(bar, before=anchor if anchor is not None else None)
        if self._tile_mode:
            box = self._media_cell_size or (TILE_DEFAULT_WIDTH, TILE_HEIGHT)
            bar.styles.width = box[0]
        else:
            bar.styles.width = "100%"
        bar.styles.height = 1
        bar.set_label(label)
        bar.display = True
        if hint is not None:
            hint.display = False
        bar.update_state(position, duration, playing)

    def hide_seek_bar(self) -> None:
        """Restore the text hint without changing the row's one-line height."""
        bar = self._seek_bar
        if bar is not None:
            if bar.dragging:
                bar.cancel_drag()
            bar.display = False
        hint = self._hint_widget
        if hint is not None:
            hint.display = bool(self._media_text)

    def update_media_hint(self, text: str) -> None:
        """Change only the hint line, never the message or its layout."""
        self._media_text = text
        if self._seek_bar_visible:
            return
        if self._hint_widget is not None:
            self._hint_widget.update(Text(text, style="#86aeb2"), layout=False)
            self._hint_widget.display = True
            return
        hint = Static(Text(text, style="#86aeb2"), classes="media-hint", markup=False)
        if self._tile_mode:
            box = self._media_cell_size or (TILE_DEFAULT_WIDTH, TILE_HEIGHT)
            hint.styles.width = box[0]
            hint.styles.height = 1
        self._hint_widget = hint
        if self._tile_mode:
            reactions = next((c for c in self.children if c.has_class("reactions")), None)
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
        self._sync_seek_bar()

    def clear_inline_player(self, player: InlineVideoWidget, poster_hint: str) -> None:
        """Remove a player and mount a fresh poster at the reserved cell size."""
        if self._inline_widget is not player:
            return
        self._inline_widget = None
        self.hide_seek_bar()
        player.cleanup()
        cell_size = self._media_cell_size or (player.cell_width, player.cell_height)
        self._media_cell_size = cell_size
        self._media_placeholder = None
        classes = "message-media media-cull-placeholder"
        if self._media_image is not None:
            poster = ImageWidget(self._media_image, classes=classes)
            poster.styles.width = cell_size[0]
            poster.styles.height = cell_size[1]
            poster._cell_box = cell_size
            self._image_widget = poster
            self.mount(poster, before=player)
        else:
            # The slot must stay an ImageWidget: _update_media_slot repaints
            # it through set_media(), which a plain Static does not have.
            placeholder = ImageWidget(
                None,
                classes=classes,
                placeholder_text=self._media_placeholder_text(),
            )
            placeholder.styles.width = cell_size[0]
            placeholder.styles.height = cell_size[1]
            placeholder._cell_box = cell_size
            self._media_placeholder = placeholder
            self.mount(placeholder, before=player)
        player.remove()
        self.update_media_hint(poster_hint)

    def set_album_active(self, active: bool) -> None:
        """Mark this widget as the active part of a selected album."""
        self.set_class(active, "-album-active")

    def _reply_quote_widget(self) -> Static | None:
        """The displayed reply quote of this row, if any."""
        if self.message.reply_to is None:
            return None
        for child in self.children:
            if child.has_class("reply-quote") and child.display:
                return child
        return None

    def _reply_hit(self, event: events.Click) -> int | None:
        """Album index of the quoted attachment under the pointer, if any."""
        reply_to = self.message.reply_to
        if reply_to is None or not reply_to.id:
            return None
        x = event.screen_x if event.screen_x is not None else self.region.x + event.x
        y = event.screen_y if event.screen_y is not None else self.region.y + event.y
        return self.reply_quote_hit(x, y)

    def _click_target(self, event: events.Click, reply_index: int | None = None) -> str:
        """Classify a click without treating hints or text as media."""
        x = event.screen_x if event.screen_x is not None else self.region.x + event.x
        y = event.screen_y if event.screen_y is not None else self.region.y + event.y
        if reply_index is None:
            reply_index = self._reply_hit(event)
        if reply_index is not None:
            return "reply"
        for surface in (
            self._image_widget,
            self._media_placeholder,
            self._inline_widget,
        ):
            if surface is None or not surface.is_mounted:
                continue
            region = surface.region
            if (
                region.width > 0
                and region.height > 0
                and region.x <= x < region.right
                and region.y <= y < region.bottom
            ):
                return "media"
        hint = self._hint_widget
        if (
            self._media_kind == "audio"
            and not self._seek_bar_visible
            and hint is not None
            and hint.display
        ):
            region = hint.region
            if region.x <= x < region.right and region.y <= y < region.bottom:
                label_columns = max(8, region.width // 3)
                if x - region.x < 2 + label_columns:
                    return "audio-label"
        return "other"

    async def _on_click(self, event: events.Click) -> None:
        event.stop()
        handler = getattr(self.app, "_handle_message_click", None)
        if handler is not None:
            reply_index = self._reply_hit(event)
            handler(
                self.widget_key,
                self._album_index,
                chain=event.chain,
                click_target=self._click_target(event, reply_index),
                reply_index=reply_index or 0,
            )

    def on_seek_bar_seek_requested(self, message: SeekRequested) -> None:
        message.stop()
        handler = getattr(self.app, "_handle_seek_requested", None)
        if handler is not None:
            handler(self.widget_key, message.position, message.final)

    def on_seek_bar_pause_toggled(self, message: PauseToggled) -> None:
        message.stop()
        handler = getattr(self.app, "_handle_seek_pause", None)
        if handler is not None:
            handler(self.widget_key)
