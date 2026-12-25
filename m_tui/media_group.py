"""Media groups: side-by-side tiles for albums and bursts of photos.

A media group is a run of consecutive photo/video items from the same sender
that are either parts of one message (same message id) or separate messages
chained within ``GROUP_WINDOW_MS`` of each other with no real text, no reply
quote and known send timestamps.  Groups of two or more render as one
:class:`MediaGroup` container that flows tiles left to right, wrapping to a
new row when the next tile does not fit; a group of one looks exactly like a
plain message.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Iterable

from rich.text import Text
from textual import events
from textual.geometry import Offset, Region, Size, Spacing
from textual.layout import ArrangeResult, Layout, WidgetPlacement
from textual.widget import Widget
from textual.widgets import Static

from .models import Message
from .reply_thumb import ReplyThumbHost

if TYPE_CHECKING:
    from .ui.widgets.message import MessageWidget

# Generated attachment caption prefixes sent by the backend when there is no
# real caption. These are hidden for image/video messages.
_GENERATED_CAPTION_PREFIXES = (
    "Shared a file:",
    "Shared an image:",
    "Shared an attachment",
    "Shared a video:",
    "Shared a photo:",
    "Shared a GIF:",
)


def _is_generated_caption(text: str, kind: str) -> bool:
    """True when the text is a backend-generated caption for an attachment.

    The kind gate is gone: file and audio attachments show their own one-row
    summary instead of the generated "Shared a file:" line, so the caption
    must be hidden for every attachment kind.  Real text sent with a file
    does not start with a generated prefix and still shows.
    """
    if not text:
        return False
    return any(text.startswith(p) for p in _GENERATED_CAPTION_PREFIXES)


# Separate messages chain into one group when each is sent within this many
# milliseconds of the previous one.
GROUP_WINDOW_MS = 60_000

# Media box height (rows) for tiles inside a group; single photos keep 16.
TILE_HEIGHT = 12
# Default media box width (columns) before anything is loaded or remembered.
TILE_DEFAULT_WIDTH = 20
# Columns between two tiles.
TILE_GAP = 2
# Gutter around a tile's content (CSS border, 1 cell per side); the
# selection border replaces the blank border on the same cells.
TILE_PADDING = 1

Entry = tuple[Message, tuple[str, str, int], int, int]


def _groupable(message: Message) -> bool:
    """True when the message is a photo/video/GIF item that may group."""
    if not message.attachment_id or message.unsent:
        return False
    return (message.attachment_kind or "file") in {"image", "video"}


def _chain_eligible(message: Message) -> bool:
    """True when a separate message may chain onto a group (rule b)."""
    if not _groupable(message):
        return False
    if message.reply_to is not None:
        return False
    if message.timestamp_ms <= 0:
        return False
    text = message.text or ""
    if text and not _is_generated_caption(text, message.attachment_kind or "file"):
        return False
    return True


def compute_media_groups(entries: list[Entry]) -> list[list[int]]:
    """Partition entry indices into units; units of 2+ are media groups.

    Consecutive parts of one message (same non-empty id) always group.
    Separate messages chain when they share a sender, both are chain
    eligible (media, no real text, no reply, known timestamp) and are sent
    within ``GROUP_WINDOW_MS`` of each other.  Everything else is a unit of
    one, which renders exactly like today.
    """
    units: list[list[int]] = []
    n = len(entries)
    i = 0
    while i < n:
        if not _groupable(entries[i][0]):
            units.append([i])
            i += 1
            continue
        group = [i]
        j = i + 1
        while j < n:
            message = entries[j][0]
            previous = entries[group[-1]][0]
            if not _groupable(message):
                break
            if str(message.id) and str(message.id) == str(previous.id):
                # Parts of one message always group (rule a).
                group.append(j)
                j += 1
                continue
            if str(message.id) == str(previous.id):
                # Two id-less items are not "parts of one message".
                break
            if message.sender != previous.sender:
                break
            if not (_chain_eligible(previous) and _chain_eligible(message)):
                break
            if abs(message.timestamp_ms - previous.timestamp_ms) > GROUP_WINDOW_MS:
                break
            group.append(j)
            j += 1
        if len(group) >= 2:
            units.append(group)
            i = j
        else:
            units.append([i])
            i += 1
    return units


@dataclass(slots=True)
class TileSpec:
    """Everything the group needs to lay out and update one tile."""

    key: tuple[str, str, int]
    message: Message
    album_index: int
    album_size: int
    selected: bool
    media_text: str | None
    media_image: object | None
    media_kind: str
    box: tuple[int, int]

    @property
    def show_hint(self) -> bool:
        return self.media_kind in {"gif", "video"} and bool(self.media_text)

    @property
    def show_reactions(self) -> bool:
        return bool(self.message.reactions) and not self.message.unsent

    @property
    def outer_size(self) -> tuple[int, int]:
        width, height = self.box
        height += 2 * TILE_PADDING
        if self.show_hint:
            height += 1
        if self.show_reactions:
            height += 1
        return width + 2 * TILE_PADDING, height


def _tile_outer_size(child: Widget) -> tuple[int, int]:
    """Outer size of a tile from its explicit styles (set by the group)."""
    width = child.styles.width
    height = child.styles.height
    w = int(width.value) if width is not None and width.is_cells else 0
    h = int(height.value) if height is not None and height.is_cells else 0
    if w <= 0 or h <= 0:
        size = child.outer_size
        w = w or size.width or TILE_DEFAULT_WIDTH + 2 * TILE_PADDING
        h = h or size.height or TILE_HEIGHT + 2 * TILE_PADDING
    return w, h


class MediaGroupLayout(Layout):
    """Flow layout: header lines, wrapped tile rows, then the counter line."""

    name = "media-group"

    def _flow(
        self, parent: Widget, children: list[Widget], width: int
    ) -> tuple[list[tuple[Widget, int, int, int, int]], int]:
        items: list[tuple[Widget, int, int, int, int]] = []
        y = 0
        x = 0
        row_height = 0
        viewport = parent.app.viewport_size
        for child in children:
            role = getattr(child, "_mg_role", "tile")
            if role in {"header", "counter"}:
                if x > 0:
                    y += row_height
                    x = 0
                    row_height = 0
                height = (
                    child.get_content_height(Size(width, 0), viewport, width) or 1
                )
                items.append((child, 0, y, width, height))
                y += height
                continue
            if role == "thumb":
                # The reply thumbnail gets its own row with its explicit
                # cell box (no padding), like a header but fixed-size.
                if x > 0:
                    y += row_height
                    x = 0
                    row_height = 0
                thumb_width, thumb_height = _tile_outer_size(child)
                items.append((child, 0, y, thumb_width, thumb_height))
                y += thumb_height
                continue
            tile_width, tile_height = _tile_outer_size(child)
            if x > 0 and x + tile_width > width:
                y += row_height
                x = 0
                row_height = 0
            items.append((child, x, y, tile_width, tile_height))
            x += tile_width + TILE_GAP
            row_height = max(row_height, tile_height)
        return items, y + row_height

    def arrange(
        self, parent: Widget, children: list[Widget], size: Size, greedy: bool = True
    ) -> ArrangeResult:
        parent.pre_layout(self)
        items, _total = self._flow(parent, children, size.width)
        return [
            WidgetPlacement(Region(x, y, w, h), Offset(0, 0), Spacing(), child)
            for child, x, y, w, h in items
        ]

    def get_content_width(self, widget: Widget, container: Size, viewport: Size) -> int:
        return container.width

    def get_content_height(
        self, widget: Widget, container: Size, viewport: Size, width: int
    ) -> int:
        _items, total = self._flow(widget, list(widget.children), width)
        return total


class MediaGroup(ReplyThumbHost, Widget):
    """One sender line, a wrapped flow of media tiles, and a dim counter line.

    The app owns the tile widgets (they live in its ``_message_widgets``
    map); the group only mounts, positions and updates them.  Children carry
    a ``_mg_role`` attribute ("header", "tile", "thumb" or "counter") that
    the layout reads.  Existing tiles are updated in place, never remounted,
    so pictures and inline players survive group updates.
    """

    DEFAULT_CSS = """
    MediaGroup {
        width: 1fr;
        height: auto;
        margin-bottom: 1;
        padding: 0 1;
    }
    MediaGroup .group-quote {
        height: auto;
        width: 1fr;
        color: #86aeb2;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    MediaGroup .group-header {
        height: auto;
        width: 1fr;
    }
    MediaGroup .group-counter {
        height: 1;
        width: 1fr;
        color: #527a80;
    }
    """

    def __init__(self) -> None:
        super().__init__()
        self._default_layout = MediaGroupLayout()
        self.tile_keys: list[tuple[str, str, int]] = []
        self.tiles: dict[tuple[str, str, int], MessageWidget] = {}
        self._apply_token = 0
        self._quote = Static("", classes="group-quote", markup=False)
        self._quote._mg_role = "header"
        self._quote.display = False
        self._header = Static("", classes="group-header", markup=False)
        self._header._mg_role = "header"
        self._counter = Static("", classes="group-counter", markup=False)
        self._counter._mg_role = "counter"

    # -- public API ------------------------------------------------------

    def _reply_quote_widget(self) -> Widget | None:
        """The group's reply quote while it is displayed, else None."""
        return self._quote if self._quote.display else None

    def apply(
        self,
        specs: list[TileSpec],
        *,
        header: Text,
        quote: str | None,
        counter: str,
        widgets: dict[tuple[str, str, int], MessageWidget],
        make_tile: Callable[[TileSpec], MessageWidget],
    ) -> None:
        """Reconcile tiles with ``specs`` and update the header/counter."""
        self._apply_token += 1
        token = self._apply_token
        if not self.is_attached:
            # Defensive: the app mounts groups before applying, so this is
            # only a safety net.  A newer apply supersedes a stale deferral.
            self.call_after_refresh(
                self._deferred_apply, token, specs, header=header, quote=quote,
                counter=counter, widgets=widgets, make_tile=make_tile,
            )
            return
        if self._header.parent is None:
            self.mount(self._quote, self._header, self._counter)
        desired = {spec.key: spec for spec in specs}
        desired_order = [spec.key for spec in specs]
        geometry_changed = desired_order != self.tile_keys
        for spec in specs:
            tile = self.tiles.get(spec.key)
            if tile is not None and _tile_outer_size(tile) != spec.outer_size:
                geometry_changed = True
                break
        quote_text = Text(quote, style="#86aeb2") if quote else None
        counter_text = Text(counter, style="#527a80")
        if (
            self._header.content != header
            or self._counter.content != counter_text
            or self._quote.display != bool(quote)
            or (quote_text is not None and self._quote.content != quote_text)
        ):
            geometry_changed = True
        if self._header.content != header:
            self._header.update(header)
        if quote_text is not None:
            if self._quote.content != quote_text:
                self._quote.update(quote_text)
            self._quote.display = True
        else:
            self._quote.display = False
        # The quote is mounted and its display state is set: mount the reply
        # thumbnail strip after it (a removed quote leaves no strip; the app
        # also passes spec None then, which removes it via set_reply_thumb).
        self._ensure_reply_thumb_strip()
        if self._counter.content != counter_text:
            self._counter.update(counter_text)

        for key in list(self.tile_keys):
            if key in desired:
                continue
            tile = self.tiles.pop(key, None)
            self.tile_keys.remove(key)
            widgets.pop(key, None)
            if tile is not None:
                tile.remove()

        new_tiles: list[MessageWidget] = []
        for spec in specs:
            tile = self.tiles.get(spec.key)
            if tile is None:
                tile = make_tile(spec)
                tile._mg_role = "tile"
                self.tiles[spec.key] = tile
                widgets[spec.key] = tile
                new_tiles.append(tile)
        if new_tiles:
            self.mount(*new_tiles, before=self._counter)
        for spec in specs:
            self._update_tile(self.tiles[spec.key], spec)
        self.tile_keys = [spec.key for spec in specs]
        self._reorder_tiles(specs)
        if geometry_changed:
            self.refresh(layout=True)

    def _deferred_apply(self, token: int, specs: list[TileSpec], **kwargs) -> None:
        """Run a deferred apply unless a newer one superseded it."""
        if token != self._apply_token or not self.is_attached:
            return
        self.apply(specs, **kwargs)

    def _reorder_tiles(self, specs: list[TileSpec]) -> None:
        """Align DOM order with spec order (prepends/inserts) without remounts."""
        ordered = [self.tiles[spec.key] for spec in specs if spec.key in self.tiles]
        current = [
            child
            for child in self.children
            if getattr(child, "_mg_role", "") == "tile"
        ]
        if [id(w) for w in ordered] == [id(w) for w in current]:
            return
        anchor: Widget = self._counter
        for tile in reversed(ordered):
            if tile.parent is self:
                self.move_child(tile, before=anchor)
                anchor = tile

    def _update_tile(self, tile: MessageWidget, spec: TileSpec) -> None:
        width, height = spec.outer_size
        if _tile_outer_size(tile) != (width, height):
            tile.styles.width = width
            tile.styles.height = height
        tile.update(
            spec.message,
            selected=spec.selected,
            album_index=spec.album_index,
            album_size=spec.album_size,
            media_text=spec.media_text,
            media_image=spec.media_image,
            media_kind=spec.media_kind,
            media_cell_size=spec.box,
        )
        box_width = spec.box[0]
        for child in tile.children:
            if child.has_class("media-hint") or child.has_class("reactions"):
                width_style = child.styles.width
                if (
                    width_style is None
                    or not width_style.is_cells
                    or width_style.value != box_width
                ):
                    child.styles.width = box_width

    def counter_text(self) -> str:
        content = self._counter.content
        return content.plain if isinstance(content, Text) else str(content)

    async def _on_click(self, event: events.Click) -> None:
        """A click on the reply quote jumps to the original message.

        Everything else bubbles exactly as before: tiles stop their own
        clicks already, and the group never selects on background clicks.
        """
        x = event.screen_x if event.screen_x is not None else self.region.x + event.x
        y = event.screen_y if event.screen_y is not None else self.region.y + event.y
        hit = self.reply_quote_hit(x, y)
        if not self.tile_keys or hit is None:
            return
        first_tile = self.tiles.get(self.tile_keys[0])
        if first_tile is None:
            return
        reply_to = first_tile.message.reply_to
        if reply_to is None or not reply_to.id:
            return
        event.stop()
        handler = getattr(self.app, "_handle_message_click", None)
        if handler is not None:
            handler(
                first_tile.widget_key,
                first_tile._album_index,
                chain=event.chain,
                click_target="reply",
                reply_index=hit,
            )


def group_counter_text(specs: Iterable[TileSpec]) -> str:
    """Dim line under a group: "2/4" for the selected tile, else "4 photos"."""
    specs = list(specs)
    total = len(specs)
    selected = next((i for i, spec in enumerate(specs) if spec.selected), None)
    if selected is not None:
        return f"{selected + 1}/{total}"
    kinds = {spec.media_kind for spec in specs}
    if kinds <= {"image"}:
        label = "photos"
    elif kinds <= {"gif", "video"}:
        label = "videos"
    else:
        label = "items"
    return f"{total} {label}"
