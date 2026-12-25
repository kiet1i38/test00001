from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from textual.geometry import Offset, Size
from textual.widgets import Input

from m_tui.attachment_rows import audio_label, caption_attachment_name
from m_tui.audio_player import AudioPlayer
from m_tui.inline_video import InlineVideoController
from m_tui.media import (
    MediaError,
    build_mpv_args,
    media_cache_key,
    probe_video_metadata,
    run_off_ui,
    write_mpv_input_conf,
)
from m_tui.media_group import TILE_HEIGHT, TILE_PADDING, compute_media_groups
from m_tui.media_size import SINGLE_MEDIA_MAX_HEIGHT, media_cell_box
from m_tui.models import Message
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
    from m_tui.controllers.selection import SelectionController
    from m_tui.media_runtime.layout import LayoutController
    from m_tui.media_runtime.native_player import NativePlayerController
    from m_tui.media_runtime.presentation import PresentationController
    from m_tui.media_runtime.queue import QueueController
    from m_tui.media_runtime.size_cache import SizeCacheController
    from m_tui.media_runtime.viewport import ViewportController
    from m_tui.rendering.messages import MessagesRenderer
    from m_tui.rendering.terminal_runtime import TerminalImagesRenderer
    from m_tui.ui.status import StatusController


@dataclass(kw_only=True, eq=False, repr=False)
class PlaybackController:
    conversation_state: ConversationState
    downloads: DownloadsState
    lifecycle: LifecycleState
    media_layout: LayoutController
    media_state: MediaState
    memory: MemoryController
    message_actions: MessageActionsController = field(init=False)
    messages: MessagesRenderer = field(init=False)
    native_player: NativePlayerController
    playback_state: PlaybackState
    presentation: PresentationController
    queue: QueueController
    resources: RuntimeResources
    selection: SelectionController
    selection_state: SelectionState
    size_cache: SizeCacheController
    status: StatusController
    terminal_images: TerminalImagesRenderer
    ui: TextualPorts
    viewport: ViewportController
    viewport_state: ViewportState

    def _sync_message_seek_bar(self, widget: MessageWidget) -> None:
        """Keep exactly one active player's SeekBar in its existing hint row."""
        thread_id = str(self.conversation_state.selected_id or "")
        cache_key = media_cache_key(thread_id, str(widget.message.attachment_id))
        audio = self.resources._audio_player
        if (
            audio is not None
            and not audio.stopped
            and audio.widget_key == widget.widget_key
            and audio.matches(thread_id, str(widget.message.id), cache_key)
        ):
            widget.show_seek_bar(
                audio.position(),
                audio.duration,
                playing=not audio.paused,
                label=audio.label,
            )
            return
        player = self.resources._inline_player
        if (
            player is not None
            and not player.stopped
            and not player.loop
            and player.message_widget is widget
            and player.matches(thread_id, str(widget.message.id), cache_key)
        ):
            widget.show_seek_bar(
                player.position(),
                player.duration,
                playing=not player.paused,
            )
            return
        widget.hide_seek_bar()

    def _refresh_inline_seek_bar(self, player: InlineVideoController) -> None:
        if self.resources._inline_player is not player or player.stopped or player.loop:
            return
        player.message_widget.show_seek_bar(
            player.position(),
            player.duration,
            playing=not player.paused,
        )

    def _handle_seek_requested(
        self,
        widget_key: tuple[str, str, int],
        position: float,
        final: bool,
    ) -> None:
        audio = self.resources._audio_player
        if audio is not None and not audio.stopped and audio.widget_key == widget_key:
            audio.seek_to(position)
            self._refresh_audio_row()
            return
        player = self.resources._inline_player
        if (
            player is not None
            and not player.stopped
            and player.seekable
            and player.message_widget.widget_key == widget_key
        ):
            player.seek_to(position)
            self._refresh_inline_seek_bar(player)

    def _handle_seek_pause(self, widget_key: tuple[str, str, int]) -> None:
        audio = self.resources._audio_player
        if audio is not None and not audio.stopped and audio.widget_key == widget_key:
            audio.toggle_pause()
            self._sync_audio_timer()
            self._refresh_audio_row()
            self.status._update_shortcuts()
            return
        player = self.resources._inline_player
        if (
            player is not None
            and not player.stopped
            and player.message_widget.widget_key == widget_key
        ):
            player.toggle_pause()
            self._refresh_inline_seek_bar(player)
            self.status._update_shortcuts()

    def _inline_cell_size(self, widget: MessageWidget | None) -> Size:
        poster = widget._image_widget if widget is not None else None
        if poster is not None:
            size = poster.content_region.size
            if size.width > 0 and size.height > 0:
                return Size(size.width, size.height)
            size = poster.outer_size
            if size.width > 0 and size.height > 0:
                return Size(size.width, size.height)
        view = self.ui.query_one("#conversation", ConversationView)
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

    @staticmethod
    def _release_inline_height_hold(widget: MessageWidget) -> None:
        if getattr(widget, "_inline_height_hold", False):
            widget.styles.min_height = None
            widget._inline_height_hold = False

    def _stop_inline(self, *, restore: bool = True, release_manual: bool = False) -> None:
        self.resources._inline_pending_resize = None
        player = self.resources._inline_player
        if player is None:
            return
        widget = player.message_widget
        if release_manual:
            self.viewport_state.media_manual_wanted.discard(player.cache_key)
            self.viewport_state.media_manual_widgets.discard(widget.widget_key)
        if restore and player.thread_id == self.conversation_state.selected_id:
            item_key = self.media_layout._media_item_key(player.cache_key, widget.widget_key)
            self.viewport_state.media_displayed.add(item_key)
        self.resources._inline_player = None
        player.stop(restore=restore)
        self._release_inline_height_hold(widget)
        self._sync_message_seek_bar(widget)
        self.status._update_shortcuts()
        self.viewport._schedule_media_cull()
        # Playback closed: the player widget and its poster can be collected.
        self.memory._gc_mark_dirty()

    def _inline_stopped(self, player: InlineVideoController) -> None:
        self._release_inline_height_hold(player.message_widget)
        if self.resources._inline_player is player:
            self.resources._inline_player = None
        self._sync_message_seek_bar(player.message_widget)
        self.status._update_shortcuts()

    def _inline_failed(self, player: InlineVideoController, message: str) -> None:
        if self.resources._inline_player is player:
            self.status._set_status(
                f"Inline video stopped: {message}",
                tone="error",
                priority=2,
                force=True,
            )

    def _inline_silent(self, player: InlineVideoController) -> None:
        if self.playback_state.inline_missing_mpv_notified:
            return
        self.playback_state.inline_missing_mpv_notified = True
        self.status._set_status(
            "mpv is not installed; playing video silently.",
            tone="busy",
            priority=1,
            force=True,
        )

    def _stop_audio(self, *, restore: bool = True) -> None:
        """Stop and reap the audio player; optionally restore its row."""
        player = self.resources._audio_player
        if player is None:
            return
        self.resources._audio_player = None
        if self.resources._audio_timer is not None:
            self.resources._audio_timer.stop()
            self.resources._audio_timer = None
        player.stop()
        if restore and player.thread_id == self.conversation_state.selected_id:
            self.presentation._refresh_media_item(player.thread_id, player.cache_key)
        self.status._update_shortcuts()
        self.viewport._schedule_media_cull()
        self.memory._gc_mark_dirty()

    def _sync_audio_timer(self) -> None:
        """Run the 10 Hz row timer only while audio is actually playing."""
        player = self.resources._audio_player
        if player is not None and not player.paused and not player.stopped:
            if self.resources._audio_timer is None:
                self.resources._audio_timer = self.ui.set_interval(0.1, self._audio_tick)
        elif self.resources._audio_timer is not None:
            self.resources._audio_timer.stop()
            self.resources._audio_timer = None

    def _audio_tick(self) -> None:
        if self.lifecycle.shutting_down or self.ui._mounted_conversation() is None:
            return
        player = self.resources._audio_player
        if player is None or player.stopped:
            return
        if player.clock.error:
            message = player.clock.error
            self._stop_audio()
            self.status._set_status(
                f"Audio playback failed: {message}",
                tone="error",
                priority=2,
                force=True,
            )
            return
        if player.clock.ended:
            # End of audio returns to the start state.
            self._stop_audio()
            return
        self._refresh_audio_row()

    def _refresh_audio_row(self) -> None:
        """Repaint only the playing audio row, nothing else."""
        player = self.resources._audio_player
        if (
            player is None
            or player.stopped
            or player.thread_id != self.conversation_state.selected_id
        ):
            return
        widget = self.resources._message_widgets.get(player.widget_key)
        if widget is None:
            return
        widget.show_seek_bar(
            player.position(),
            player.duration,
            playing=not player.paused,
            label=player.label,
        )

    async def _toggle_audio(self, thread_id: str, message: Message) -> None:
        """'o' on an audio message: play, pause, resume or restart."""
        cache_key = self.size_cache._cache_key_for(message)
        player = self.resources._audio_player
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
                self.status._update_shortcuts()
                return
        if not self.ui.mpv_available():
            self.status._set_status(
                "mpv is not installed; audio cannot play here. F5 still saves the file.",
                tone="error",
                priority=2,
                force=True,
            )
            return
        if cache_key in self.downloads.media_failed:
            self.queue._retry_media_download(message)
            self.status._set_status("Retrying download...", tone="busy", priority=1, force=True)
            return
        if cache_key not in self.media_state.media_ready:
            self.queue._retry_media_download(message)
            self.status._set_status("Downloading audio...", tone="busy", priority=1, force=True)
            return
        path = self.media_state.media_ready[cache_key]
        duration = self.media_state.media_duration.get(cache_key, 0.0)
        if duration <= 0 and self.ui.ffmpeg_available():
            try:
                duration = await run_off_ui(self.ui.get_probe_video_duration(), path)
                self.media_state.media_duration[cache_key] = duration
            except MediaError:
                duration = 0.0
        widget = self.messages._message_widget_for(message)
        if widget is None:
            self.status._set_status(
                "The audio message is no longer visible.",
                tone="error",
                priority=2,
                force=True,
            )
            return
        # One player at a time: starting audio stops a video/GIF or other audio.
        self._stop_inline()
        self._stop_audio()
        label = audio_label(caption_attachment_name(str(message.text)))
        player = AudioPlayer(
            thread_id=thread_id,
            message_id=str(message.id),
            cache_key=cache_key,
            widget_key=widget.widget_key,
            path=path,
            duration=duration,
            label=label,
            audio_output=self.resources._inline_audio_output,
        )
        self.resources._audio_player = player
        player.start()
        self._sync_audio_timer()
        self._refresh_audio_row()
        self.status._update_shortcuts()
        self.status._set_status(
            "Playing audio; o pauses, Esc stops, Left/Right seek 5 s.",
            priority=1,
            force=True,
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
        start_paused: bool = False,
    ) -> None:
        widget = self.messages._message_widget_for(message)
        if widget is None:
            self.status._set_status(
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
        poster_hint = (
            self.presentation._media_display_for(message, widget_key=widget.widget_key)[0]
            or "▶ video, press o to play"
        )
        measured_size = self._inline_cell_size(widget)
        item_key = self.media_layout._media_item_key(cache_key, widget.widget_key)
        reserved_size = (
            self.viewport_state.media_cell_sizes.get(item_key) or widget._media_cell_size
        )
        if reserved_size is None or min(reserved_size) <= 0:
            reserved_size = (measured_size.width, measured_size.height)
        cell_size = measured_size
        if metadata.width > 0 and metadata.height > 0:
            pixel_size = (metadata.width, metadata.height)
            self.size_cache._learn_media_pixel_size(cache_key, pixel_size)
            tile = widget._tile_mode
            max_width = self.media_layout._media_available_width()
            if tile:
                max_width -= 2 * TILE_PADDING
            desired_size = media_cell_box(
                pixel_size,
                max(1, max_width),
                TILE_HEIGHT if tile else SINGLE_MEDIA_MAX_HEIGHT,
                tile=tile,
            )
            if desired_size[1] > reserved_size[1]:
                scale = reserved_size[1] / desired_size[1]
                cell_size = Size(
                    max(1, round(desired_size[0] * scale)),
                    max(1, reserved_size[1]),
                )
            else:
                cell_size = Size(*desired_size)
            if desired_size != reserved_size:
                self.viewport_state.pending_media_boxes[item_key] = desired_size
                self.media_layout._schedule_media_box_settle()
        else:
            reserved_size = (measured_size.width, measured_size.height)
        remembered_size = reserved_size
        self.viewport_state.media_cell_sizes[item_key] = remembered_size
        self.viewport_state.media_displayed.add(item_key)
        widget._media_cell_size = remembered_size
        if cell_size.height < remembered_size[1] and not widget._tile_mode:
            height = widget.region.height or widget.virtual_region.height
            if height > 0:
                widget.styles.min_height = height
                widget._inline_height_hold = True
        player = self.ui.inline_player(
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
            kitty=self.playback_state.kitty_graphics,
            sixel=False,
            start_position=start_position,
            start_paused=start_paused,
            audio_output=self.resources._inline_audio_output,
            audio_available=self.ui.mpv_available(),
            on_stop=self._inline_stopped,
            on_error=self._inline_failed,
            on_silent=self._inline_silent,
        )
        self.resources._inline_player = player
        widget.show_inline_player(player.widget, player.hint_text)
        player.start()
        self._refresh_inline_seek_bar(player)
        if not player.stopped and not player.silent_notified:
            self.status._set_status(
                (
                    "Paused inline; o resumes, Esc stops, f opens full screen."
                    if start_paused
                    else "Playing inline; o pauses, Esc stops, f opens full screen."
                ),
                priority=1,
                force=True,
            )
        self.status._update_shortcuts()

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
                (
                    m
                    for m in self.conversation_state.current_messages
                    if str(m.id) == str(message_id)
                ),
                None,
            )
        if message is None:
            return
        cache_key = media_cache_key(thread_id, str(message.attachment_id))
        player = self.resources._inline_player
        if (
            player is not None
            and player.matches(thread_id, str(message_id), cache_key)
            and start_position == 0.0
        ):
            player.toggle_pause()
            self._refresh_inline_seek_bar(player)
            self.status._update_shortcuts()
            return
        if not self.ui.ffmpeg_available():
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
            self.status._set_status(
                f"Could not read video metadata: {exc}",
                tone="error",
                priority=2,
                force=True,
            )
            return
        self.media_state.media_duration[cache_key] = metadata.duration
        if self.native_player._use_win_gdi_player():
            self._stop_inline()
            self._stop_audio()
            self.native_player._launch_win_gdi_player(
                path, metadata, loop=loop, start_position=start_position
            )
            return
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
        captured = self.message_actions._action_message("full screen")
        if captured is None:
            return
        thread_id, message_id, message = captured
        entries = compute_widget_keys(self.conversation_state.current_messages)
        units = compute_media_groups(entries)
        selected = self.selection._selected_entry(entries, units)
        if selected is not None:
            message = entries[selected[1]][0]
            message_id = str(message.id)
        else:
            active_idx = self.selection_state.album_cursor.get(message_id, 0)
            parts = [m for m in self.conversation_state.current_messages if str(m.id) == message_id]
            if parts and active_idx < len(parts):
                message = parts[active_idx]
        kind = message.attachment_kind or "file"
        cache_key = self.size_cache._cache_key_for(message)
        detected = self.media_state.media_detected.get(cache_key, kind)
        if not (detected in {"gif", "video"} or kind == "video"):
            self.status._set_status("Full screen is available for videos.", priority=1, force=True)
            return
        if cache_key not in self.media_state.media_ready:
            self.status._set_status("Download the video before playing it.", priority=1, force=True)
            return
        player = self.resources._inline_player
        position = 0.0
        if player is not None and player.matches(thread_id, str(message.id), cache_key):
            position = player.position()
        self._stop_inline()
        await self._play_video_fullscreen(
            thread_id,
            str(message.id),
            self.media_state.media_ready[cache_key],
            detected == "gif",
            start_position=position,
        )

    def _restart_inline_after_resize(
        self,
        old_player: InlineVideoController,
        position: float,
        paused: bool,
        generation: int,
    ) -> None:
        if (
            generation != self.playback_state.inline_resize_generation
            or self.resources._inline_player is not old_player
            or old_player.stopped
        ):
            return
        if self.lifecycle.modal_depth:
            self.resources._inline_pending_resize = (old_player, position, paused, generation)
            return
        message = next(
            (
                m
                for m in self.conversation_state.current_messages
                if str(m.id) == old_player.message_id
                and media_cache_key(old_player.thread_id, str(m.attachment_id))
                == old_player.cache_key
            ),
            None,
        )
        if message is None or self.conversation_state.selected_id != old_player.thread_id:
            self._stop_inline()
            return
        path = old_player.path
        metadata = old_player.metadata
        loop = old_player.loop
        thread_id = old_player.thread_id
        self._stop_inline()
        widget = self.messages._message_widget_for(message)
        if widget is not None and widget._image_widget is not None:
            # The restored poster was pinned to the old player's cell box.
            # Let it auto-size once at the new terminal geometry before the
            # replacement player measures it.
            widget._image_widget.styles.width = "auto"
            widget._image_widget.styles.height = "auto"
            widget._image_widget.refresh(layout=True)
        self.ui.call_after_refresh(
            self._start_inline_after_resize_layout,
            thread_id,
            message,
            path,
            metadata,
            loop,
            position,
            paused,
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
        paused: bool,
        generation: int,
    ) -> None:
        if (
            generation != self.playback_state.inline_resize_generation
            or self.resources._inline_player is not None
            or self.conversation_state.selected_id != thread_id
            or self.lifecycle.shutting_down
        ):
            return
        self._start_inline_video(
            thread_id,
            message,
            path,
            metadata,
            loop,
            start_position=position,
            start_paused=paused,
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
        if self.ui._mounted_conversation() is None:
            return
        if self.native_player._use_win_gdi_player():
            try:
                metadata = await run_off_ui(probe_video_metadata, path)
            except MediaError as exc:
                self.status._set_status(
                    f"Could not read video metadata: {exc}",
                    tone="error",
                    priority=2,
                    force=True,
                )
                return
            self.native_player._launch_win_gdi_player(
                path, metadata, loop=loop, start_position=start_position
            )
            return
        if not self.ui.mpv_available():
            self.status._set_status(
                "mpv is not installed; cannot play video. Press F5 to save it instead.",
                tone="error",
                priority=2,
                force=True,
            )
            return
        if self.native_player._use_native_video_window():
            self.native_player._launch_native_mpv(path, loop=loop, start_position=start_position)
            return
        # Private input.conf binding ESC and q to quit.
        import tempfile

        conf_dir = Path(tempfile.mkdtemp(prefix="m-tui-mpv-"))
        input_conf = write_mpv_input_conf(conf_dir)
        # GIFs loop; videos don't.
        args = build_mpv_args(
            path,
            loop=loop,
            kitty_graphics=self.playback_state.kitty_graphics,
            input_conf_path=input_conf,
            start_position=start_position,
        )
        # Capture scroll position and focus before suspending.
        view = self.ui.query_one("#conversation", ConversationView)
        saved_scroll = view.scroll_offset
        saved_focus = self.ui.focused()
        self.status._set_status("Playing in mpv; press q or Esc to return.", priority=1, force=True)
        exit_code = 0
        try:
            with self.ui.suspend():
                # No timeout: long videos must not be killed.
                result = subprocess.run(args, check=False)
                exit_code = result.returncode
        except OSError as exc:
            self.status._set_status(
                f"Could not launch mpv: {exc}", tone="error", priority=2, force=True
            )
        finally:
            # Cleanup the private input.conf.
            try:
                input_conf.unlink(missing_ok=True)
                conf_dir.rmdir()
            except OSError:
                pass
        if self.lifecycle.shutting_down:
            return
        # Nonzero exit shows a clear message.
        if exit_code != 0:
            self.status._set_status(
                f"mpv exited with code {exit_code}; returned to the chat.",
                tone="error",
                priority=2,
                force=True,
            )
        # Repaint without recomposing the app: refresh layout and re-send
        # only the image widgets so kitty re-transmits them.
        self.ui.refresh(layout=True)
        self.ui.call_after_refresh(
            self._restore_after_suspend, thread_id, message_id, saved_scroll, saved_focus
        )

    def _restore_after_suspend(
        self, thread_id: str, message_id: str, saved_scroll: Offset, saved_focus: object
    ) -> None:
        """Restore scroll, focus, and re-send image widgets after mpv exits.

        Does NOT recompose the app — only refreshes layout and resets
        existing image slots so their terminal images are re-transmitted.
        """
        if self.lifecycle.shutting_down or self.conversation_state.selected_id != thread_id:
            return
        view = self.ui._mounted_conversation()
        if view is None:
            return
        view.scroll_to(x=saved_scroll.x, y=saved_scroll.y, animate=False)
        # Re-send image widgets so the terminal re-receives the image data.
        self.terminal_images._resend_image_widgets()
        if (
            self.selection_state.message_cursor_thread_id == thread_id
            and self.selection_state.message_cursor_id == message_id
            and self.selection._message_for_cursor() is not None
        ):
            view.focus()
        else:
            self.ui.query_one("#composer", Input).focus()
