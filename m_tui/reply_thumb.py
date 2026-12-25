"""Reply-quote thumbnail strips: small still pictures under a reply quote.

A reply to a photo, video or GIF shows tiny previews of the quoted
attachments under its "Reply to ..." line.  The host widgets (MessageWidget
and MediaGroup) own the strip through this mixin; the app pushes the spec
and the decoded small images.  The reserved cell box never changes when a
picture arrives, so rows stay still.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.widgets import Static

if TYPE_CHECKING:
    from textual.widget import Widget

    from .ui.widgets.image import ImageWidget

REPLY_THUMB_MAX_WIDTH = 10
REPLY_THUMB_PAIR_WIDTH = 7
REPLY_THUMB_MAX_HEIGHT = 3


@dataclass(frozen=True, slots=True)
class ReplyThumbItem:
    """One picture in a reply thumbnail strip."""

    cache_key: str          # media cache key of the target attachment
    label: str              # muted text while there is no picture: "Photo" / "Video"
    box: tuple[int, int]    # reserved cells (width, height); never changes on load
    album_index: int        # index of the attachment within the quoted message


@dataclass(frozen=True, slots=True)
class ReplyThumbSpec:
    """Everything a host needs to reserve and label a reply thumbnail strip."""

    items: tuple[ReplyThumbItem, ...]
    remaining: int = 0      # attachments not shown as pictures

    @property
    def more_text(self) -> str:
        """Text of the trailing '+N' indicator, or '' when nothing remains."""
        return f"\u2026 +{self.remaining}" if self.remaining else ""

    @property
    def width(self) -> int:
        """Total cells: child widths plus a 1-column gap between children."""
        widths = [item.box[0] for item in self.items]
        if self.remaining:
            widths.append(len(self.more_text))
        if not widths:
            return 0
        return sum(widths) + (len(widths) - 1)

    @property
    def height(self) -> int:
        """Total cells: the tallest child (pictures, or the 1-row '+N')."""
        heights = [item.box[1] for item in self.items]
        if self.remaining:
            heights.append(1)
        return max(heights) if heights else 0


class ReplyThumbStrip(Horizontal):
    """One child row of the host: picture slots plus an optional '+N' label.

    Children are one ImageWidget per item (class "reply-thumb", explicit
    box) followed by a muted Static (class "reply-more") when items remain.
    The strip's own width/height come from inline styles set from the spec;
    a picture arriving never changes any size.
    """

    DEFAULT_CSS = """
    ReplyThumbStrip {
        layout: horizontal;
        overflow: hidden;
        color: #86aeb2;
        margin: 0;
        padding: 0;
        width: auto;
        height: auto;
    }
    ReplyThumbStrip .reply-thumb {
        margin: 0 1 0 0;
        padding: 0;
    }
    ReplyThumbStrip .reply-more {
        margin: 0 1 0 0;
        padding: 0;
        color: #86aeb2;
        height: 1;
    }
    ReplyThumbStrip .reply-thumb:last-child,
    ReplyThumbStrip .reply-more:last-child {
        margin-right: 0;
    }
    """

    def __init__(self) -> None:
        super().__init__(classes="reply-thumbs")
        self._mg_role = "thumb"
        self._spec: ReplyThumbSpec | None = None
        self._slots: list[ImageWidget] = []
        self._more: Static | None = None
        self._images: dict[str, object] = {}
        self._composed = False

    def compose(self) -> ComposeResult:
        self._composed = True
        if self._spec is not None:
            yield from self._build_children(self._spec)

    # -- children ---------------------------------------------------------

    def _build_children(self, spec: ReplyThumbSpec) -> list[Widget]:
        """Create the child widgets for ``spec``; the import is lazy."""
        from .ui.widgets.image import ImageWidget

        children: list[Widget] = []
        self._slots = []
        for item in spec.items:
            slot = ImageWidget(
                self._images.get(item.cache_key),
                classes="reply-thumb",
                placeholder_text=item.label,
            )
            slot.styles.width = item.box[0]
            slot.styles.height = item.box[1]
            slot._error_text = item.label
            self._slots.append(slot)
            children.append(slot)
        self._more = None
        if spec.remaining:
            self._more = Static(spec.more_text, classes="reply-more", markup=False)
            self._more.styles.width = len(spec.more_text)
            self._more.styles.height = 1
            children.append(self._more)
        return children

    def _remove_all_children(self) -> None:
        for child in list(self.children):
            child.remove()
        self._slots = []
        self._more = None

    def _update_children_in_place(
        self, old: ReplyThumbSpec, new: ReplyThumbSpec
    ) -> None:
        """Update children when the item count and '+N' presence are unchanged."""
        for index, (old_item, new_item) in enumerate(zip(old.items, new.items)):
            slot = self._slots[index]
            if (
                slot.styles.width != new_item.box[0]
                or slot.styles.height != new_item.box[1]
            ):
                slot.styles.width = new_item.box[0]
                slot.styles.height = new_item.box[1]
            slot._error_text = new_item.label
            if old_item.cache_key != new_item.cache_key:
                slot.set_media(
                    self._images.get(new_item.cache_key),
                    placeholder_text=new_item.label,
                )
            elif old_item.label != new_item.label:
                slot.set_placeholder_text(new_item.label)
        if new.remaining:
            if self._more is None:
                self._more = Static(
                    new.more_text, classes="reply-more", markup=False
                )
                self._more.styles.width = len(new.more_text)
                self._more.styles.height = 1
                self.mount(self._more)
            else:
                content = self._more.content
                current = (
                    content.plain if hasattr(content, "plain") else str(content)
                )
                if current != new.more_text:
                    self._more.update(new.more_text)
                self._more.styles.width = len(new.more_text)
        elif self._more is not None:
            self._more.remove()
            self._more = None

    # -- public API -------------------------------------------------------

    @property
    def slots(self) -> list[ImageWidget]:
        """The ImageWidget children, one per spec item."""
        return list(self._slots)

    def apply_spec(self, spec: ReplyThumbSpec | None) -> None:
        """Apply a new spec: update in place when possible, else rebuild.

        Safe to call before the strip is composed: the spec is stored and
        ``compose`` builds the children from it.
        """
        if spec == self._spec:
            return
        old = self._spec
        self._spec = spec
        if spec is not None:
            self.styles.width = spec.width
            self.styles.height = spec.height
        if not self.is_attached or not self._composed:
            return
        if spec is None:
            self._remove_all_children()
            return
        if (
            old is not None
            and len(old.items) == len(spec.items)
            and bool(old.remaining) == bool(spec.remaining)
        ):
            self._update_children_in_place(old, spec)
        else:
            self._remove_all_children()
            self.mount(*self._build_children(spec))

    def set_images(self, images: dict[str, object] | None) -> None:
        """Push decoded small images (cache_key -> PIL image); None clears."""
        new_images = dict(images) if images else {}
        self._images = new_images
        if self._spec is None or not self._composed:
            return
        for item, slot in zip(self._spec.items, self._slots):
            image = new_images.get(item.cache_key)
            if slot._image is not image:
                slot.set_media(image, placeholder_text=item.label)

    def hit(self, x: int, y: int) -> int | None:
        """Screen point -> album index on a picture, 0 elsewhere on the strip.

        Returns None when the point is outside the strip.
        """
        if not self.is_attached:
            return None
        region = self.region
        if region.width <= 0 or region.height <= 0:
            return None
        if not (region.x <= x < region.right and region.y <= y < region.bottom):
            return None
        if self._spec is not None:
            for item, slot in zip(self._spec.items, self._slots):
                if not slot.is_attached:
                    continue
                slot_region = slot.region
                if slot_region.width <= 0 or slot_region.height <= 0:
                    continue
                if (
                    slot_region.x <= x < slot_region.right
                    and slot_region.y <= y < slot_region.bottom
                ):
                    return item.album_index
        return 0


class ReplyThumbHost:
    """Mixin for MessageWidget and MediaGroup: one thumbnail strip per host."""

    _reply_thumb: ReplyThumbSpec | None = None      # class-level defaults
    _reply_thumb_strip: ReplyThumbStrip | None = None
    _reply_thumb_visible: bool = False              # on screen in the last pass

    def set_reply_thumb(self, spec: ReplyThumbSpec | None) -> None:
        """Set the thumbnail spec; mount, update or remove the strip in place."""
        current = self._reply_thumb
        if spec == current:
            self._ensure_reply_thumb_strip()
            return
        self._reply_thumb = spec
        strip = self._reply_thumb_strip
        if spec is None:
            if strip is not None:
                self._reply_thumb_strip = None
                if strip.parent is not None:
                    strip.remove()
                    self.refresh(layout=True)
            return
        if strip is not None and strip.parent is self:
            strip.apply_spec(spec)
            self.refresh(layout=True)
            return
        self._reply_thumb_strip = None
        self._ensure_reply_thumb_strip()

    def _build_reply_thumb_strip(self) -> ReplyThumbStrip:
        """Create the strip widget for the current spec."""
        strip = ReplyThumbStrip()
        spec = self._reply_thumb
        if spec is not None:
            strip.apply_spec(spec)
        self._reply_thumb_strip = strip
        return strip

    def _ensure_reply_thumb_strip(self) -> None:
        """Mount the strip after the quote when both are attached; else no-op."""
        if not self.is_attached:
            return
        if self._reply_thumb is None:
            return
        quote = self._reply_quote_widget()
        if quote is None or quote.parent is not self:
            return
        strip = self._reply_thumb_strip
        if strip is not None and strip.parent is self:
            return
        self.mount(self._build_reply_thumb_strip(), after=quote)
        self.refresh(layout=True)

    def _reply_quote_widget(self) -> Widget | None:
        """The displayed reply quote widget; overridden by each host."""
        return None

    def reply_quote_hit(self, x: int, y: int) -> int | None:
        """Screen point -> 0 on the quote text, strip.hit on the strip, else None."""
        quote = self._reply_quote_widget()
        if quote is not None and quote.is_attached:
            region = quote.region
            if region.width > 0 and region.height > 0:
                if region.x <= x < region.right and region.y <= y < region.bottom:
                    return 0
        strip = self._reply_thumb_strip
        if strip is not None:
            return strip.hit(x, y)
        return None
