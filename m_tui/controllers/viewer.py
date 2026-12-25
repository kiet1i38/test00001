from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image as PILImage
from rich.text import Text
from textual.geometry import Offset
from textual.widgets import Static

from m_tui import view_once as view_once_flow
from m_tui.media import (
    MediaError,
    media_cache_key,
    probe_video_metadata,
    read_display_pixel_size,
    run_off_ui,
)
from m_tui.media_group import compute_media_groups
from m_tui.media_viewer import MediaViewer, MediaViewerResult
from m_tui.models import Message
from m_tui.rendering.labels import _sent_view_once_text
from m_tui.rendering.widget_keys import compute_widget_keys
from m_tui.runtime import RuntimeResources
from m_tui.state.conversation import ConversationState
from m_tui.state.downloads import DownloadsState
from m_tui.state.lifecycle import LifecycleState
from m_tui.state.media import MediaState
from m_tui.state.playback import PlaybackState
from m_tui.state.selection import SelectionState
from m_tui.state.viewport import ViewportState
from m_tui.ui.ports import TextualPorts
from m_tui.ui.widgets.conversation import ConversationView
from m_tui.ui.widgets.message import MessageWidget

if TYPE_CHECKING:
    from m_tui.controllers.memory import MemoryController
    from m_tui.controllers.message_actions import MessageActionsController
    from m_tui.controllers.playback import PlaybackController
    from m_tui.controllers.selection import SelectionController
    from m_tui.media_runtime.native_player import NativePlayerController
    from m_tui.media_runtime.presentation import PresentationController
    from m_tui.media_runtime.queue import QueueController
    from m_tui.media_runtime.size_cache import SizeCacheController
    from m_tui.media_runtime.viewport import ViewportController
    from m_tui.rendering.messages import MessagesRenderer
    from m_tui.ui.status import StatusController


@dataclass(kw_only=True, eq=False, repr=False)
class ViewerController:
    conversation_state: ConversationState
    downloads: DownloadsState
    lifecycle: LifecycleState
    media_state: MediaState
    memory: MemoryController
    message_actions: MessageActionsController = field(init=False)
    messages: MessagesRenderer
    native_player: NativePlayerController
    playback: PlaybackController
    playback_state: PlaybackState
    presentation: PresentationController
    queue: QueueController
    resources: RuntimeResources
    selection: SelectionController
    selection_state: SelectionState
    size_cache: SizeCacheController
    status: StatusController
    ui: TextualPorts
    viewport: ViewportController
    viewport_state: ViewportState

    async def _open_selected_media(self, *, enlarge: bool = False) -> None:
        """Open the selected item; ``o`` keeps inline video, double-click enlarges."""
        captured = self.message_actions._action_message("open")
        if captured is None:
            return
        thread_id, message_id, message = captured
        sent_note = _sent_view_once_text(message)
        if sent_note:
            self.status._set_status(sent_note, tone="busy", priority=1, force=True)
            return
        if view_once_flow.photo_open_mode(message):
            self.ui.run_worker(
                self.ui.view_once(thread_id, message),
                name="m-tui-open-view-once",
                exclusive=False,
                exit_on_error=False,
            )
            return
        if not message.attachment_id:
            self.status._set_status(
                "The selected message has no attachment.",
                tone="busy",
                priority=1,
                force=True,
            )
            return
        kind = message.attachment_kind or "file"

        if kind == "audio":
            await self.playback._toggle_audio(thread_id, message)
            return
        if kind in {"file", ""}:
            self.status._set_status("Press F5 to save this file.", priority=1, force=True)
            return

        # Resolve the selected tile: for groups this is the tile's own
        # message, so every action hits exactly that photo.
        entries = compute_widget_keys(self.conversation_state.current_messages)
        units = compute_media_groups(entries)
        selected = self.selection._selected_entry(entries, units)
        unit = units[selected[0]] if selected is not None else None
        if selected is not None:
            message = entries[selected[1]][0]
            message_id = str(message.id)
        else:
            active_idx = self.selection_state.album_cursor.get(message_id, 0)
            album_parts = [
                m for m in self.conversation_state.current_messages if str(m.id) == message_id
            ]
            if album_parts and active_idx < len(album_parts):
                message = album_parts[active_idx]

        cache_key = self.size_cache._cache_key_for(message)
        self.viewport_state.media_manual_wanted.add(cache_key)
        self.media_state.media_poster_failed.discard(cache_key)
        selected_widget = self.messages._message_widget_for(message)
        if selected_widget is not None:
            self.viewport_state.media_manual_widgets.add(selected_widget.widget_key)

        if cache_key in self.downloads.media_failed:
            self.queue._retry_media_download(message)
            self.status._set_status("Retrying download...", tone="busy", priority=1, force=True)
            return
        if cache_key not in self.media_state.media_ready:
            self.queue._retry_media_download(message)
            self.status._set_status("Downloading...", tone="busy", priority=1, force=True)
            return

        if cache_key in self.media_state.media_revalidating:
            # A disk cache hit is visible before its asynchronous type probe
            # finishes.  Wait without blocking the UI rather than mistaking a
            # cached GIF for a still photo or a one-shot video.
            self.status._set_status("Detecting media type...", tone="busy", priority=1, force=True)
            try:
                async with asyncio.timeout(10):
                    while cache_key in self.media_state.media_revalidating:
                        await asyncio.sleep(0.05)
            except TimeoutError:
                self.status._set_status(
                    "Media type detection timed out. Press o to retry.",
                    tone="error",
                    priority=2,
                    force=True,
                )
                return
            if (
                self.lifecycle.shutting_down
                or self.conversation_state.selected_id != thread_id
                or self.selection_state.message_cursor_id != message_id
            ):
                return
            current = next(
                (
                    item
                    for item in self.conversation_state.current_messages
                    if str(item.id) == str(message.id)
                    and str(item.attachment_id) == str(message.attachment_id)
                    and not item.unsent
                ),
                None,
            )
            if current is None or cache_key not in self.media_state.media_ready:
                return
            message = current

        path = self.media_state.media_ready[cache_key]
        detected = self.media_state.media_detected.get(cache_key, kind)
        if self.lifecycle.modal_depth:
            return

        if detected == "image" and kind == "image":
            await self._open_photo(
                thread_id, message_id, message, cache_key, selected_widget, entries, selected, unit
            )
        elif detected in {"gif", "video"} or kind == "video":
            if enlarge:
                await self._open_enlarged_video(
                    thread_id, message, path, detected == "gif", selected_widget
                )
            else:
                await self.playback._play_video(
                    thread_id, message_id, path, detected == "gif", message=message
                )
        else:
            self.status._set_status("Press F5 to save this attachment.", priority=1, force=True)

    async def _open_photo(
        self, thread_id, message_id, message, cache_key, selected_widget, entries, selected, unit
    ) -> None:
        if self.playback_state.media_viewer_opening:
            return
        self.playback_state.media_viewer_opening = True
        try:
            self._begin_media_viewer(thread_id, message, cache_key, selected_widget)
            # Load a larger, viewer-sized decode off-thread from the cache
            # file — do NOT reuse the inline thumbnail.  The initial decode
            # finishes before the modal opens, preserving today's error path.
            self.status._set_status(
                "Loading full-size photo...", tone="busy", priority=1, force=True
            )
            image_cache: dict[str, PILImage.Image] = {}
            try:
                image_cache[cache_key] = await self._load_viewer_photo(thread_id, cache_key)
            except MediaError:
                # A chat switch during the decode may already have claimed
                # the viewer state for the new chat; never reset that.
                if (
                    self.conversation_state.selected_id == thread_id
                    and self.playback_state.media_viewer_key == cache_key
                ):
                    self._reset_media_viewer_state()
                    self.status._set_status(
                        "Photo failed to load. Press o to retry.",
                        tone="error",
                        priority=2,
                        force=True,
                    )
                return
            if self.lifecycle.shutting_down or self.conversation_state.selected_id != thread_id:
                return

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
                    if self.media_state.media_detected.get(item_key, item_kind) != "image":
                        continue  # skip GIFs and videos
                    photos.append((i, item, item_key))
                photo_pos = next(
                    (p for p, (i, _m, _k) in enumerate(photos) if i == selected[1]),
                    None,
                )
                if photo_pos is not None and len(photos) > 1:
                    position_text = f"{photo_pos + 1}/{len(photos)}"
                    on_step = self._make_viewer_step(
                        thread_id, entries, photos, photo_pos, image_cache
                    )

            async def photo_loader(item_key: str) -> PILImage.Image:
                image = image_cache.pop(item_key, None)
                if image is not None:
                    return image
                return await self._load_viewer_photo(thread_id, item_key)

            await self.message_actions._push_modal(
                MediaViewer(
                    kind="photo",
                    item_key=cache_key,
                    photo_loader=photo_loader,
                    position_text=position_text,
                    on_step=on_step,
                    kitty=self.playback_state.kitty_graphics,
                    sixel=self.playback_state.sixel_graphics,
                ),
                thread_id,
                lambda result: self._media_viewer_closed(thread_id, message_id, result),
            )
        finally:
            self.playback_state.media_viewer_opening = False

    def _begin_media_viewer(
        self,
        thread_id: str,
        message: Message,
        cache_key: str,
        widget: MessageWidget | None,
    ) -> None:
        view = self.ui.query_one("#conversation", ConversationView)
        self.resources._media_viewer_scroll = view.scroll_offset
        self.resources._media_viewer_focus = self.ui.focused()
        self.playback_state.media_viewer_key = cache_key
        self.playback_state.media_viewer_widget = widget.widget_key if widget is not None else None
        self.playback_state.media_viewer_message_id = str(message.id)
        self.resources._media_viewer_resume_inline = None

    def _reset_media_viewer_state(self) -> None:
        self.playback_state.media_viewer_key = None
        self.playback_state.media_viewer_widget = None
        self.playback_state.media_viewer_message_id = None
        self.resources._media_viewer_resume_inline = None
        self.resources._media_viewer_scroll = None
        self.resources._media_viewer_focus = None

    def _media_widget_key_for_cache(
        self, thread_id: str, cache_key: str
    ) -> tuple[str, str, int] | None:
        for key in self.resources._message_widgets:
            if key[1] and media_cache_key(thread_id, key[1]) == cache_key:
                return key
        return None

    async def _load_viewer_photo(self, thread_id: str, cache_key: str) -> PILImage.Image:
        path = self.media_state.media_ready.get(cache_key)
        if path is None or not path.exists():
            raise MediaError("Photo file is missing")
        from m_tui.media import VIEWER_IMAGE_MAX_PX

        image = await run_off_ui(
            self.ui.get_load_display_image(),
            path,
            VIEWER_IMAGE_MAX_PX[0],
            VIEWER_IMAGE_MAX_PX[1],
            draft=False,
        )
        try:
            source_size = await run_off_ui(read_display_pixel_size, path)
        except MediaError:
            source_size = image.size
        if self.lifecycle.shutting_down or self.conversation_state.selected_id != thread_id:
            raise MediaError("Photo is no longer available in this chat")
        self.size_cache._learn_media_pixel_size(cache_key, source_size)
        self.playback_state.media_viewer_key = cache_key
        widget_key = self._media_widget_key_for_cache(thread_id, cache_key)
        self.playback_state.media_viewer_widget = widget_key
        widget = self.resources._message_widgets.get(widget_key) if widget_key else None
        if widget is not None:
            self.playback_state.media_viewer_message_id = str(widget.message.id)
            self.viewport_state.media_manual_widgets.add(widget.widget_key)
        self.viewport_state.media_manual_wanted.add(cache_key)
        self.presentation._refresh_media_item(thread_id, cache_key)
        return image

    def _make_viewer_step(
        self,
        thread_id: str,
        entries: list[tuple[Message, tuple[str, str, int], int, int]],
        photos: list[tuple[int, Message, str]],
        start_pos: int,
        image_cache: dict[str, PILImage.Image],
    ) -> Callable[[int], Awaitable[tuple[str, str] | None]]:
        """Closure stepping the shared viewer through a group's photos."""
        state = {"pos": start_pos}

        async def step(delta: int) -> tuple[str, str] | None:
            new_pos = state["pos"] + delta
            if new_pos < 0 or new_pos >= len(photos):
                return None
            if self.lifecycle.shutting_down or self.conversation_state.selected_id != thread_id:
                return None
            entry_index, message, cache_key = photos[new_pos]
            current = next(
                (
                    item
                    for item in self.conversation_state.current_messages
                    if str(item.id) == str(message.id)
                    and str(item.attachment_id) == str(message.attachment_id)
                    and not item.unsent
                ),
                None,
            )
            if current is None or cache_key not in self.media_state.media_ready:
                return None
            try:
                image_cache[cache_key] = await self._load_viewer_photo(thread_id, cache_key)
            except MediaError:
                return None
            state["pos"] = new_pos
            self.playback_state.media_viewer_widget = entries[entry_index][1]
            return cache_key, f"{new_pos + 1}/{len(photos)}"

        return step

    async def _open_enlarged_video(
        self,
        thread_id: str,
        message: Message,
        path: Path,
        loop: bool,
        widget: MessageWidget | None,
    ) -> None:
        """Open the modal viewer, or fall back to fullscreen playback.

        Opening awaits (a metadata probe here, a decode for photos) while
        the viewer state is already claimed, so a second open — a
        double-click racing the ``o`` key — must not overwrite that state.
        """
        if self.playback_state.media_viewer_opening:
            return
        self.playback_state.media_viewer_opening = True
        try:
            await self._open_enlarged_video_now(thread_id, message, path, loop, widget)
        finally:
            self.playback_state.media_viewer_opening = False

    async def _open_enlarged_video_now(
        self,
        thread_id: str,
        message: Message,
        path: Path,
        loop: bool,
        widget: MessageWidget | None,
    ) -> None:
        cache_key = media_cache_key(thread_id, str(message.attachment_id))
        can_play_modal = self.ui.ffmpeg_available()
        # Metadata first: a probe failure must leave any inline playback
        # untouched, so nothing is stopped and no viewer state is claimed
        # until the metadata is in hand.
        metadata = None
        inline = self.resources._inline_player
        if (
            inline is not None
            and not inline.stopped
            and inline.matches(thread_id, str(message.id), cache_key)
        ):
            metadata = inline.metadata
        if can_play_modal and metadata is None:
            try:
                metadata = await run_off_ui(probe_video_metadata, path)
            except MediaError as exc:
                if self.lifecycle.shutting_down or self.conversation_state.selected_id != thread_id:
                    return
                self.status._set_status(
                    f"Could not read video metadata: {exc}",
                    tone="error",
                    priority=2,
                    force=True,
                )
                return
            if (
                self.lifecycle.shutting_down
                or self.lifecycle.modal_depth
                or self.conversation_state.selected_id != thread_id
            ):
                return

        player = self.resources._inline_player
        position = 0.0
        start_paused = False
        resume_inline = None
        if (
            player is not None
            and not player.stopped
            and player.matches(thread_id, str(message.id), cache_key)
        ):
            position = player.position()
            start_paused = player.paused
            resume_inline = (
                thread_id,
                cache_key,
                player.message_widget.widget_key,
                player.metadata,
                player.loop,
            )
        self._begin_media_viewer(thread_id, message, cache_key, widget)
        self.resources._media_viewer_resume_inline = resume_inline
        # Hand off the clock before the viewer starts its own player: there
        # is never an interval with two audible players for the same item.
        self.playback._stop_inline()
        self.playback._stop_audio()
        if self.native_player._use_win_gdi_player() and metadata is not None:
            self._reset_media_viewer_state()
            self.media_state.media_duration[cache_key] = metadata.duration
            self.native_player._launch_win_gdi_player(
                path, metadata, loop=loop, start_position=position
            )
            return
        if not can_play_modal or metadata is None:
            self._reset_media_viewer_state()
            await self.playback._play_video_fullscreen(
                thread_id,
                str(message.id),
                path,
                loop,
                start_position=position,
            )
            return
        self.media_state.media_duration[cache_key] = metadata.duration
        await self.message_actions._push_modal(
            MediaViewer(
                kind="gif" if loop else "video",
                item_key=cache_key,
                path=path,
                metadata=metadata,
                start_position=position,
                start_paused=start_paused,
                audio_output=self.resources._inline_audio_output,
                audio_available=self.ui.mpv_available(),
                kitty=self.playback_state.kitty_graphics,
                sixel=False,
            ),
            thread_id,
            lambda result: self._media_viewer_closed(thread_id, str(message.id), result),
        )

    async def _media_viewer_closed(
        self,
        thread_id: str,
        message_id: str,
        result: object,
    ) -> None:
        resume_inline = self.resources._media_viewer_resume_inline
        viewed_key = self.playback_state.media_viewer_widget
        scroll = self.resources._media_viewer_scroll
        focus = self.resources._media_viewer_focus
        self._reset_media_viewer_state()
        status = self.ui.query_one("#status", Static)
        content = status.content
        status_text = content.plain if isinstance(content, Text) else str(content)
        if status_text == "Loading full-size photo...":
            self.status._set_status("", force=True)
        self.viewport._schedule_media_cull()
        self.memory._gc_mark_dirty()

        if isinstance(result, MediaViewerResult):
            viewed_key = self._media_widget_key_for_cache(thread_id, result.item_key) or viewed_key
        if viewed_key is not None:
            # Closing leaves the last viewed tile selected without rebuilding
            # the message list or moving its scroll position.
            widget = self.resources._message_widgets.get(viewed_key)
            if widget is not None and str(widget.message.id):
                previous_cursor_id = self.selection_state.message_cursor_id
                self.selection_state.message_cursor_thread_id = thread_id
                self.selection_state.message_cursor_id = str(widget.message.id)
                self.selection_state.album_cursor[str(widget.message.id)] = widget._album_index
                message_id = str(widget.message.id)
                self.messages._refresh_selection_render(previous_cursor_id)

        if (
            resume_inline is not None
            and isinstance(result, MediaViewerResult)
            and result.kind in {"video", "gif"}
            and result.item_key == resume_inline[1]
            and self.conversation_state.selected_id == thread_id
        ):
            _thread_id, cache_key, widget_key, metadata, loop = resume_inline
            message = next(
                (
                    item
                    for item in self.conversation_state.current_messages
                    if str(item.id) == widget_key[0]
                    and str(item.attachment_id) == widget_key[1]
                    and not item.unsent
                ),
                None,
            )
            path = self.media_state.media_ready.get(cache_key)
            if message is not None and path is not None and path.exists():
                self.playback._start_inline_video(
                    thread_id,
                    message,
                    path,
                    metadata,
                    loop,
                    start_position=result.position,
                    start_paused=not result.was_playing,
                )
        self.ui.call_after_refresh(self._restore_media_viewer_state, thread_id, scroll, focus)

    def _restore_media_viewer_state(
        self,
        thread_id: str,
        scroll: Offset | None,
        focus: object | None,
    ) -> None:
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.conversation_state.selected_id != thread_id
        ):
            return
        view = self.ui._mounted_conversation()
        if view is None:
            return
        if scroll is not None:
            view.scroll_to(
                x=scroll.x,
                y=scroll.y,
                animate=False,
                immediate=True,
                release_anchor=False,
                force=True,
            )
        if focus is not None and getattr(focus, "is_mounted", False):
            focus.focus()

    def _close_media_viewer_for_unsent(self, thread_id: str, message_id: str) -> None:
        if (
            self.conversation_state.selected_id != thread_id
            or self.playback_state.media_viewer_message_id != str(message_id)
            or not isinstance(self.ui.screen(), MediaViewer)
        ):
            return
        self.ui.screen().action_force_close()
        self.status._set_status(
            "Message unsent; media viewer closed.",
            tone="busy",
            priority=2,
            force=True,
        )
