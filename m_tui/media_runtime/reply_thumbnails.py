from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image as PILImage

from m_tui.media import (
    INLINE_IMAGE_HEADROOM,
    extract_poster_frame,
    poster_cache_path,
    run_off_ui,
)
from m_tui.media_runtime.decoder import _shrink_image
from m_tui.media_size import UNKNOWN_MEDIA_PIXEL_SIZE, media_cell_box
from m_tui.models import Message
from m_tui.reply_text import is_messenger_label
from m_tui.reply_thumb import (
    REPLY_THUMB_MAX_HEIGHT,
    REPLY_THUMB_MAX_WIDTH,
    REPLY_THUMB_PAIR_WIDTH,
    ReplyThumbHost,
    ReplyThumbItem,
    ReplyThumbSpec,
)
from m_tui.runtime import RuntimeResources
from m_tui.state.conversation import ConversationState
from m_tui.state.downloads import DownloadsState
from m_tui.state.lifecycle import LifecycleState
from m_tui.state.media import MediaState
from m_tui.state.thumbnails import ThumbnailsState
from m_tui.ui.ports import TextualPorts
from m_tui.ui.widgets.message import MessageWidget

if TYPE_CHECKING:
    from m_tui.controllers.composer import ComposerController
    from m_tui.media_runtime.disk_cache import DiskCacheController
    from m_tui.media_runtime.layout import LayoutController
    from m_tui.media_runtime.queue import QueueController
    from m_tui.media_runtime.size_cache import SizeCacheController


@dataclass(kw_only=True, eq=False, repr=False)
class ReplyThumbnailsController:
    composer: ComposerController = field(init=False)
    conversation_state: ConversationState
    disk_cache: DiskCacheController
    downloads: DownloadsState
    lifecycle: LifecycleState
    media_layout: LayoutController = field(init=False)
    media_state: MediaState
    queue: QueueController = field(init=False)
    resources: RuntimeResources
    size_cache: SizeCacheController
    thumbnails: ThumbnailsState
    ui: TextualPorts

    def _index_reply_targets(self, messages: list[Message]) -> None:
        """Index every message by id: its album parts, in display order."""
        targets: dict[str, list[Message]] = {}
        # Refilled by _reply_thumb_for for every host of this same render.
        self.thumbnails.reply_thumb_targets.clear()
        for message in messages:
            if not message.id:
                continue
            targets.setdefault(str(message.id), []).append(message)
        self.thumbnails.reply_targets = targets

    def _reply_thumb_for(self, message: Message) -> ReplyThumbSpec | None:
        """Thumbnail spec for one reply row, None when it quotes no media."""
        reply_to = message.reply_to
        if reply_to is None or not reply_to.id or message.unsent:
            return None
        targets = self.thumbnails.reply_targets.get(str(reply_to.id))
        if (
            not targets
            or is_messenger_label(str(targets[0].text))
            # A view-once photo is never thumbnailed, opened or not.
            or targets[0].view_once
        ):
            return None
        # Album index is the position in the album, not among the pictures.
        candidates = [
            (index, item)
            for index, item in enumerate(targets)
            if item.attachment_id
            and not item.unsent
            and (item.attachment_kind or "file") in {"image", "video"}
        ]
        if not candidates:
            return None
        # Every attachment of the quote counts, shown as a picture or not.
        all_attachments = sum(1 for item in targets if item.attachment_id)
        first_index, first = candidates[0]
        if len(candidates) == 1:
            return ReplyThumbSpec(
                items=(self._reply_thumb_item(first, first_index, REPLY_THUMB_MAX_WIDTH),),
                remaining=all_attachments - 1,
            )
        second_index, second = candidates[1]
        pair = ReplyThumbSpec(
            items=(
                self._reply_thumb_item(first, first_index, REPLY_THUMB_PAIR_WIDTH),
                self._reply_thumb_item(second, second_index, REPLY_THUMB_PAIR_WIDTH),
            ),
            remaining=all_attachments - 2,
        )
        if pair.width > self.media_layout._media_available_width():
            # Narrow window: one picture, the rest counted as hidden.
            return ReplyThumbSpec(items=(pair.items[0],), remaining=all_attachments - 1)
        return pair

    def _reply_thumb_item(
        self, target: Message, album_index: int, max_width: int
    ) -> ReplyThumbItem:
        """One reserved thumbnail for one attachment of the quoted message."""
        cache_key = self.size_cache._cache_key_for(target)
        self.thumbnails.reply_thumb_targets[cache_key] = target
        box = self.thumbnails.reply_thumb_boxes.get((cache_key, max_width))
        if box is None:
            box = (max_width, REPLY_THUMB_MAX_HEIGHT)
            pixel_size = self.size_cache._media_pixel_size_for(target, cache_key, None)
            if pixel_size != UNKNOWN_MEDIA_PIXEL_SIZE:
                box = media_cell_box(pixel_size, max_width, REPLY_THUMB_MAX_HEIGHT)
            # Learned once: an arriving picture never changes a reserved row.
            self.thumbnails.reply_thumb_boxes[(cache_key, max_width)] = box
        label = "Photo" if (target.attachment_kind or "") == "image" else "Video"
        return ReplyThumbItem(cache_key=cache_key, label=label, box=box, album_index=album_index)

    def _reply_thumb_px(self) -> tuple[int, int]:
        """Pixel box a thumbnail decodes at: the cells it may show in."""
        from textual_image._terminal import get_cell_size

        cell = get_cell_size()
        return (
            max(
                1,
                round(REPLY_THUMB_MAX_WIDTH * max(1, cell.width) * INLINE_IMAGE_HEADROOM),
            ),
            max(
                1,
                round(REPLY_THUMB_MAX_HEIGHT * max(1, cell.height) * INLINE_IMAGE_HEADROOM),
            ),
        )

    def _reply_thumb_hosts(self) -> list[ReplyThumbHost]:
        """Mounted rows and groups that carry a reply thumbnail."""
        hosts: list[ReplyThumbHost] = [
            widget
            for widget in self.resources._message_widgets.values()
            if not widget._tile_mode and widget._reply_thumb is not None
        ]
        hosts.extend(
            group for group in self.resources._media_groups if group._reply_thumb is not None
        )
        return hosts

    def _reply_thumb_images(self, spec: ReplyThumbSpec) -> dict[str, object]:
        """The small decodes this spec can show now, by cache key."""
        images: dict[str, object] = {}
        for item in spec.items:
            stored = self.thumbnails.reply_thumbs.get(item.cache_key)
            if stored is not None:
                images[item.cache_key] = stored[1]
        return images

    def _push_reply_images(self, host: ReplyThumbHost, *, visible: bool = True) -> None:
        """Give one host the pictures it shows now, or free them."""
        spec = host._reply_thumb
        strip = host._reply_thumb_strip
        if spec is None or strip is None:
            return
        strip.set_images(self._reply_thumb_images(spec) if visible else {})

    def _sync_reply_row(self, widget: MessageWidget, message: Message) -> None:
        """Refresh one row's quote and thumbnails for ``message``.

        Called before ``update(message)``, so the widget's own message is
        still the old one and must not be read here.
        """
        reply_to = message.reply_to
        if reply_to is not None:
            widget.set_reply_quote(self.composer._reply_quote_text(reply_to))
        widget.set_reply_thumb(self._reply_thumb_for(message))
        self._push_reply_images(widget, visible=widget._reply_thumb_visible)

    def _drive_reply_thumb(self, cache_key: str) -> None:
        """Advance one visible thumbnail: disk cache, download or decode."""
        target = self.thumbnails.reply_thumb_targets.get(cache_key)
        if target is None:
            return
        needed = self._reply_thumb_px()
        stored = self.thumbnails.reply_thumbs.get(cache_key)
        if stored is not None and (stored[0][0] >= needed[0] and stored[0][1] >= needed[1]):
            # Keep the LRU order: a shown thumbnail is the most recent one.
            self.thumbnails.reply_thumbs[cache_key] = self.thumbnails.reply_thumbs.pop(cache_key)
            return
        if (
            cache_key in self.thumbnails.reply_thumb_failed
            or cache_key in self.downloads.media_failed
            or cache_key in self.downloads.media_retry_pending
        ):
            return
        if cache_key not in self.media_state.media_ready:
            self.disk_cache._try_load_from_disk_cache(
                target, cache_key, target.attachment_kind or "file"
            )
            if (
                cache_key not in self.media_state.media_ready
                and cache_key not in self.downloads.media_loading
                and self.queue._eligible_for_auto_download(target)
            ):
                self.queue._enqueue_media_download(target)
            return
        if (
            cache_key not in self.media_state.media_detected
            or cache_key in self.media_state.media_image_loading
            or cache_key in self.thumbnails.reply_thumb_loading
        ):
            return
        path = self.media_state.media_ready.get(cache_key)
        thread_id = self.conversation_state.selected_id
        if path is None or thread_id is None:
            return
        self.media_state.media_load_token_counter += 1
        token = self.media_state.media_load_token_counter
        self.thumbnails.reply_thumb_loading[cache_key] = token
        self.ui.run_worker(
            self._do_load_reply_thumb(
                cache_key,
                path,
                thread_id,
                str(target.attachment_id),
                needed,
                token,
            ),
            name="m-tui-reply-thumb",
            exclusive=False,
            exit_on_error=False,
        )

    async def _do_load_reply_thumb(
        self,
        cache_key: str,
        path: Path,
        thread_id: str,
        attachment_id: str,
        box_px: tuple[int, int],
        token: int,
    ) -> None:
        """Decode one small still off the UI thread; no pixel work elsewhere."""

        def current() -> bool:
            return bool(
                self.thumbnails.reply_thumb_loading.get(cache_key) == token
                and thread_id == self.conversation_state.selected_id
                and not self.lifecycle.shutting_down
                and cache_key in self.thumbnails.reply_thumb_targets
            )

        try:
            source = path
            if self.media_state.media_detected.get(cache_key) in {"gif", "video"}:
                poster = self.media_state.media_poster.get(cache_key)
                if poster is None or not poster.exists():
                    poster = poster_cache_path(thread_id, attachment_id)
                    if not poster.exists():
                        await run_off_ui(extract_poster_frame, path, poster)
                    self.media_state.media_poster[cache_key] = poster
                source = poster
            async with self.resources._decode_slots:
                decoded = self.media_state.media_images.get(cache_key)
                if decoded is None:
                    decoded = self.media_state.media_poster_images.get(cache_key)
                if isinstance(decoded, PILImage.Image):
                    image = await run_off_ui(_shrink_image, decoded, box_px)
                else:
                    image = await run_off_ui(
                        self.ui.get_load_display_image(), source, box_px[0], box_px[1]
                    )
            if not current():
                return
            self.thumbnails.reply_thumbs[cache_key] = (box_px, image)
            self.thumbnails.reply_thumb_failed.discard(cache_key)
        except Exception:
            # A late failure from a closed chat must not mark it failed.
            if current():
                self.thumbnails.reply_thumb_failed.add(cache_key)
        finally:
            if self.thumbnails.reply_thumb_loading.get(cache_key) == token:
                self.thumbnails.reply_thumb_loading.pop(cache_key, None)
            # Push a finished picture into the visible slots at once.  This
            # cannot loop: a stored decode satisfies the size check, a failure
            # leaves the key in _reply_thumb_failed, and a discarded result
            # still has its newer token in _reply_thumb_loading.
            self._refresh_reply_thumbs(cache_key)

    def _refresh_reply_thumbs(self, cache_key: str) -> None:
        """Repaint only the thumbnails of one attachment."""
        if self.lifecycle.shutting_down:
            return
        if cache_key in self.thumbnails.reply_thumb_active:
            self._drive_reply_thumb(cache_key)
        for host in self._reply_thumb_hosts():
            spec = host._reply_thumb
            if spec is None:
                continue
            if not any(item.cache_key == cache_key for item in spec.items):
                continue
            # Off-screen hosts drop their pictures so terminal memory is freed.
            self._push_reply_images(host, visible=host._reply_thumb_visible)

    def _evict_reply_thumbs(self) -> None:
        """Drop the oldest thumbnails which are not on screen."""
        for cache_key in list(self.thumbnails.reply_thumbs):
            if len(self.thumbnails.reply_thumbs) <= self.ui._MAX_REPLY_THUMBS():
                break
            if cache_key in self.thumbnails.reply_thumb_active:
                continue
            self.thumbnails.reply_thumbs.pop(cache_key, None)
