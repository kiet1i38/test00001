from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from m_tui.attachment_rows import (
    audio_label,
    audio_row_text,
    caption_attachment_name,
    file_row_text,
)
from m_tui.media import format_duration, media_cache_key
from m_tui.media_group import MediaGroup
from m_tui.models import Message
from m_tui.rendering.terminal_images import _cleanup_image_widget
from m_tui.runtime import RuntimeResources
from m_tui.state.conversation import ConversationState
from m_tui.state.downloads import DownloadsState
from m_tui.state.lifecycle import LifecycleState
from m_tui.state.media import MediaState
from m_tui.ui.ports import TextualPorts
from m_tui.ui.widgets.conversation import ConversationView
from m_tui.ui.widgets.message import MessageWidget

if TYPE_CHECKING:
    from m_tui.media_runtime.decoder import DecoderController
    from m_tui.media_runtime.disk_cache import DiskCacheController
    from m_tui.media_runtime.layout import LayoutController
    from m_tui.media_runtime.queue import QueueController
    from m_tui.media_runtime.reply_thumbnails import ReplyThumbnailsController
    from m_tui.media_runtime.size_cache import SizeCacheController
    from m_tui.media_runtime.viewport import ViewportController
    from m_tui.rendering.messages import MessagesRenderer


@dataclass(kw_only=True, eq=False, repr=False)
class PresentationController:
    conversation_state: ConversationState
    decoder: DecoderController
    disk_cache: DiskCacheController
    downloads: DownloadsState
    lifecycle: LifecycleState
    media_layout: LayoutController = field(init=False)
    media_state: MediaState
    messages: MessagesRenderer = field(init=False)
    queue: QueueController
    reply_thumbnails: ReplyThumbnailsController
    resources: RuntimeResources
    size_cache: SizeCacheController
    ui: TextualPorts
    viewport: ViewportController

    def _media_display_for_widget(
        self,
        message: Message,
        widget_key: tuple[str, str, int],
        *,
        tile: bool = False,
        available: int | None = None,
    ) -> tuple[str | None, object | None, str, tuple[int, int] | None]:
        media_text, media_image, media_kind = self._media_display_for(
            message, widget_key=widget_key
        )
        cell_size = None
        if media_kind in {"image", "video"} and message.attachment_id and not message.unsent:
            cell_size = self.media_layout._media_box_for_widget(
                message,
                widget_key,
                media_image,
                tile=tile,
                available=available,
            )
        return media_text, media_image, media_kind, cell_size

    def _update_media_widget(self, widget: MessageWidget) -> None:
        thread_id = self.conversation_state.selected_id
        if (
            thread_id is None
            or self.conversation_state.rendered_thread_id != thread_id
            or self.ui._mounted_conversation() is None
        ):
            return
        parent = widget.parent
        if isinstance(parent, MediaGroup):
            # Tiles are laid out by their group; re-apply the whole group so
            # box sizes stay consistent across its tiles.
            self.messages._reapply_group(parent)
            return
        media_text, media_image, media_kind, cell_size = self._media_display_for_widget(
            widget.message, widget.widget_key
        )
        if media_image is None:
            _cleanup_image_widget(widget._image_widget)
        # Quotes and thumbnails only change in _render_messages; this runs for
        # dozens of rows on every scroll pass.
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
            self.lifecycle.shutting_down
            or self.conversation_state.selected_id != thread_id
            or self.conversation_state.rendered_thread_id != thread_id
            or self.ui._mounted_conversation() is None
        ):
            return
        seen_groups: set[int] = set()
        for widget in list(self.resources._message_widgets.values()):
            attachment_id = str(widget.message.attachment_id)
            if attachment_id and media_cache_key(thread_id, attachment_id) == cache_key:
                parent = widget.parent
                if isinstance(parent, MediaGroup):
                    if id(parent) in seen_groups:
                        continue
                    seen_groups.add(id(parent))
                self._update_media_widget(widget)
        self.reply_thumbnails._refresh_reply_thumbs(cache_key)
        self.viewport._schedule_media_cull()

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
        cache_key = self.size_cache._cache_key_for(message)
        player = self.resources._inline_player
        if (
            player is not None
            and not player.stopped
            and player.matches(
                str(self.conversation_state.selected_id or ""), str(message.id), cache_key
            )
            and (widget_key is None or player.message_widget.widget_key == widget_key)
        ):
            return (
                player.hint_text,
                self.media_state.media_poster_images.get(cache_key),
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
        if cache_key in self.downloads.media_retry_pending:
            label = "photo" if kind == "image" else "video"
            return f"Loading {label}...", None, kind
        if cache_key in self.downloads.media_failed:
            label = "Photo" if kind == "image" else "Video"
            reason = self.downloads.media_errors.get(cache_key, "")
            detail = f": {reason}" if reason else ""
            return f"{label} failed to load{detail}. Press o to retry.", None, kind

        wanted = self.viewport._media_key_wanted(cache_key)
        show_image = (
            wanted
            if widget_key is None
            else self.viewport._media_widget_wanted(widget_key, cache_key)
        )
        if cache_key not in self.media_state.media_ready and wanted:
            self.disk_cache._try_load_from_disk_cache(message, cache_key, kind)
        if cache_key in self.media_state.media_revalidating:
            label = "photo" if kind == "image" else "video"
            return f"Loading {label}...", None, kind
        if cache_key in self.media_state.media_ready:
            detected = self.media_state.media_detected.get(cache_key, kind)
            is_video = detected in {"gif", "video"} or kind == "video"
            if is_video:
                duration = self.media_state.media_duration.get(cache_key)
                label = "GIF" if detected == "gif" else "video"
                if duration is not None and duration > 0:
                    hint = f"\u25b6 {label} {format_duration(duration)}, press o to play"
                else:
                    hint = f"\u25b6 {label}, press o to play"
                poster_img = (
                    self.media_state.media_poster_images.get(cache_key) if show_image else None
                )
                if poster_img is not None and self.decoder._media_stored_too_small(cache_key):
                    # The shown size grew past this decode; decode again.
                    self.media_state.media_poster_images.pop(cache_key, None)
                    self.media_state.media_decoded_bytes.pop(cache_key, None)
                    self.media_state.media_decode_box.pop(cache_key, None)
                    poster_img = None
                if (
                    wanted
                    and self.media_state.media_poster_images.get(cache_key) is None
                    and cache_key not in self.media_state.media_poster_failed
                    and cache_key not in self.media_state.media_image_loading
                ):
                    self.decoder._load_media_image_off_thread(
                        cache_key,
                        thread_id=str(self.conversation_state.selected_id or ""),
                        attachment_id=str(message.attachment_id),
                    )
                return hint, poster_img, "video"
            img = self.media_state.media_images.get(cache_key) if show_image else None
            if img is not None and self.decoder._media_stored_too_small(cache_key):
                # The shown size grew past this decode; decode again larger.
                self.media_state.media_images.pop(cache_key, None)
                self.media_state.media_decoded_bytes.pop(cache_key, None)
                self.media_state.media_decode_box.pop(cache_key, None)
                img = None
            if img is not None:
                return None, img, "image"
            if (
                wanted
                and self.media_state.media_images.get(cache_key) is None
                and cache_key not in self.media_state.media_image_loading
            ):
                self.decoder._load_media_image_off_thread(
                    cache_key,
                    thread_id=str(self.conversation_state.selected_id or ""),
                    attachment_id=str(message.attachment_id),
                )
            return "Loading photo...", None, "image"
        if cache_key in self.downloads.media_loading:
            label = "photo" if kind == "image" else "video"
            return f"Loading {label}...", None, kind
        if self.queue._eligible_for_auto_download(message):
            if wanted:
                self.queue._enqueue_media_download(message)
            label = "photo" if kind == "image" else "video"
            return f"Loading {label}...", None, kind
        label = "Photo" if kind == "image" else "Video"
        return f"{label} not downloaded. Press o to fetch.", None, kind

    def _media_row_width(self) -> int:
        """Column budget for one-line attachment rows (audio/file)."""
        try:
            view = self.ui.query_one("#conversation", ConversationView)
            width = view.content_region.width or view.size.width
        except Exception:
            width = self.lifecycle.width
        return max(16, width - 4)

    def _audio_display_for(
        self,
        message: Message,
        cache_key: str,
        widget_key: tuple[str, str, int] | None,
    ) -> tuple[str | None, object | None, str]:
        """Row text for an audio attachment: player row or load state."""
        thread_id = str(self.conversation_state.selected_id or "")
        player = self.resources._audio_player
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
        if (
            cache_key in self.downloads.media_retry_pending
            or cache_key in self.downloads.media_loading
        ):
            return "Loading audio...", None, "audio"
        if cache_key in self.downloads.media_failed:
            reason = self.downloads.media_errors.get(cache_key, "")
            detail = f": {reason}" if reason else ""
            return f"Audio failed to load{detail}. Press o to retry.", None, "audio"
        wanted = (
            self.viewport._media_key_wanted(cache_key)
            if widget_key is None
            else self.viewport._media_widget_wanted(widget_key, cache_key)
        )
        if cache_key not in self.media_state.media_ready and wanted:
            self.disk_cache._try_load_from_disk_cache(message, cache_key, "audio")
        if cache_key in self.media_state.media_revalidating:
            return "Loading audio...", None, "audio"
        if cache_key not in self.media_state.media_ready:
            if self.queue._eligible_for_auto_download(message):
                if wanted:
                    self.queue._enqueue_media_download(message)
                return "Loading audio...", None, "audio"
            return "Audio not downloaded. Press o to fetch.", None, "audio"
        duration = self.media_state.media_duration.get(cache_key, 0.0)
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
