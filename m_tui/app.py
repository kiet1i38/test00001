"""Compose the Windows messenger UI and own the Textual lifecycle."""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
from collections.abc import Callable
from functools import partial

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.widgets import Input, ListView, Static

from m_tui import gc_tune
from m_tui import view_once as view_once_flow
from m_tui.bindings import binding
from m_tui.clipboard import (
    cleanup_stale_temp_dirs,
    is_windows_ctrl_v_pressed,
    is_windows_terminal_foreground,
    windows_clipboard_has_non_text_media,
)
from m_tui.composition import Controllers
from m_tui.controllers.window_controller import MESSAGE_WINDOW_GROW
from m_tui.inline_video import InlineVideoController
from m_tui.media import (
    MAX_AUTO_DOWNLOAD_BYTES,
    MAX_DECODED_IMAGE_BYTES,
    detect_media_kind,
    ffmpeg_available,
    load_display_image,
    malloc_trim,
    mpv_available,
    probe_video_duration,
    run_off_ui,
)
from m_tui.media_group import MediaGroup, _is_generated_caption
from m_tui.media_render import prepare_image_renderable
from m_tui.models import Backend
from m_tui.rendering.labels import _display_emoji, _kind_label, _sent_view_once_text
from m_tui.rendering.terminal_images import (
    _HALFCELL_STYLE_CACHE,
    _SIXEL_BAND_CACHE,
    _SIXEL_PENDING_WAITERS,
    _install_safe_tgp_cleanup,
    _kitty_graphics_supported,
    _safe_tgp_delete,
    _sixel_graphics_supported,
)
from m_tui.rendering.widget_keys import compute_widget_keys
from m_tui.runtime import RuntimeResources
from m_tui.services.session import SessionController
from m_tui.staging import StagingStrip
from m_tui.state.composer import ComposerState
from m_tui.state.conversation import ConversationState
from m_tui.state.downloads import DownloadsState
from m_tui.state.history import HistoryState
from m_tui.state.lifecycle import LifecycleState
from m_tui.state.media import MediaState
from m_tui.state.playback import PlaybackState
from m_tui.state.selection import SelectionState
from m_tui.state.thumbnails import ThumbnailsState
from m_tui.state.viewport import ViewportState
from m_tui.ui.ports import TextualPorts
from m_tui.ui.screens.attachment_picker import AttachmentItem, AttachmentPicker
from m_tui.ui.styles import CSS
from m_tui.ui.widgets.conversation import ConversationView
from m_tui.ui.widgets.image import ImageWidget
from m_tui.ui.widgets.inbox import ConversationItem, InboxListView
from m_tui.ui.widgets.inputs import (
    _PASTE_KEYS,
    ComposerInput,
    FixedWidthInput,
    SearchInput,
)
from m_tui.ui.widgets.message import MessageWidget
from m_tui.ui.widgets.new_messages import NewMessagesButton, new_messages_label


class MessengerApp(App[None]):
    """A two-pane messenger that explicitly opens chats before reading them."""

    TITLE = "M/TUI"
    SUB_TITLE = "Dark ink messenger"
    AUTO_REFRESH_SECONDS = 3.0
    NARROW_WIDTH = 76
    TIGHT_HEIGHT = 24
    NEW_MESSAGE_ID_LIMIT = 1000
    MALLOC_TRIM_INTERVAL = 3.0
    MESSAGE_WINDOW_MINIMUM = 80
    MESSAGE_WINDOW_GROW = MESSAGE_WINDOW_GROW
    MESSAGE_WINDOW_TRIM_TARGET = 80
    MESSAGE_WINDOW_TRIM_THRESHOLD = 200
    MESSAGE_WINDOW_IDLE_SECONDS = 4.0
    HISTORY_PAINT_MAX_WITHHELD = 3
    HISTORY_PAINT_MAX_SECONDS = 0.05
    # Reply thumbnails kept decoded off-screen; active ones are never evicted.
    _MAX_REPLY_THUMBS = 64

    CSS = CSS

    BINDINGS = [
        Binding("ctrl+q", "quit", "Quit", show=False),
        Binding("ctrl+r", "refresh", "Refresh", show=False),
        Binding("escape", "back", "Back", show=False),
        Binding("ctrl+end", "latest", "Newest message", show=False),
        Binding("/", "search", "Search", show=False),
        Binding("f2", "emoji", "Emoji", show=False),
        Binding("f3", "send_image", "Send image", show=False),
        Binding("f4", "send_file", "Send file", show=False),
        Binding("f5", "save_attachment", "Save attachment", show=False),
        Binding("f6", "cycle_view_once", "View once", show=False),
    ]

    def __init__(
        self,
        backend: Backend,
        *,
        demo: bool = False,
        inline_audio_output: str | None = None,
    ) -> None:
        super().__init__()
        self._resources = RuntimeResources(demo=demo, inline_audio_output=inline_audio_output)
        self._conversation_state = ConversationState()
        self._selection_state = SelectionState()
        self._composer_state = ComposerState()
        self._lifecycle = LifecycleState()
        self._media_state = MediaState()
        self._viewport_state = ViewportState()
        self._history_state = HistoryState()
        self._downloads = DownloadsState()
        self._playback_state = PlaybackState()
        self._thumbnails = ThumbnailsState()
        self._playback_state.kitty_graphics = _kitty_graphics_supported()
        self._playback_state.sixel_graphics = _sixel_graphics_supported()
        ui = TextualPorts(
            AUTO_REFRESH_SECONDS=lambda: self.AUTO_REFRESH_SECONDS,
            HISTORY_KEY_THROTTLE=lambda: self.HISTORY_KEY_THROTTLE,
            HISTORY_PAINT_MAX_SECONDS=lambda: self.HISTORY_PAINT_MAX_SECONDS,
            MALLOC_TRIM_INTERVAL=lambda: self.MALLOC_TRIM_INTERVAL,
            MESSAGE_WINDOW_GROW=lambda: self.MESSAGE_WINDOW_GROW,
            MESSAGE_WINDOW_IDLE_SECONDS=lambda: self.MESSAGE_WINDOW_IDLE_SECONDS,
            MESSAGE_WINDOW_MINIMUM=lambda: self.MESSAGE_WINDOW_MINIMUM,
            MESSAGE_WINDOW_TRIM_TARGET=lambda: self.MESSAGE_WINDOW_TRIM_TARGET,
            MESSAGE_WINDOW_TRIM_THRESHOLD=lambda: self.MESSAGE_WINDOW_TRIM_THRESHOLD,
            NARROW_WIDTH=lambda: self.NARROW_WIDTH,
            NEW_MESSAGE_ID_LIMIT=lambda: self.NEW_MESSAGE_ID_LIMIT,
            _MAX_REPLY_THUMBS=lambda: self._MAX_REPLY_THUMBS,
            _background_screens=lambda: self._background_screens,
            _display=lambda *args, **kwargs: self._display(*args, **kwargs),
            _mounted_conversation=self._mounted_conversation,
            _screen_stack=lambda: self._screen_stack,
            batch_update=self.batch_update,
            call_after_refresh=self.call_after_refresh,
            call_later=self.call_later,
            clipboard=lambda: self.clipboard,
            copy_to_clipboard=lambda text: self.copy_to_clipboard(text),
            display=super()._display,
            driver=lambda: getattr(self, "_driver", None),
            focused=lambda: self.focused,
            get_MAX_DECODED_IMAGE_BYTES=lambda: MAX_DECODED_IMAGE_BYTES,
            get_detect_media_kind=lambda: detect_media_kind,
            ffmpeg_available=lambda: ffmpeg_available(),
            is_windows_ctrl_v_pressed=lambda: is_windows_ctrl_v_pressed(),
            is_windows_terminal_foreground=lambda: is_windows_terminal_foreground(),
            get_load_display_image=lambda: load_display_image,
            get_malloc_trim=lambda: malloc_trim,
            mpv_available=lambda: mpv_available(),
            get_prepare_image_renderable=lambda: prepare_image_renderable,
            get_probe_video_duration=lambda: probe_video_duration,
            windows_clipboard_has_non_text_media=lambda: windows_clipboard_has_non_text_media(),
            inline_player=partial(InlineVideoController, self),
            install_cleanup=lambda renderable: _install_safe_tgp_cleanup(renderable, self),
            is_headless=lambda: self.is_headless,
            push_screen=self.push_screen,
            query_one=self.query_one,
            refresh=self.refresh,
            run_worker=self.run_worker,
            screen=lambda: self.screen,
            set_interval=self.set_interval,
            set_timer=self.set_timer,
            size=lambda: self.size,
            suspend=lambda: self.suspend(),
            view_once=partial(view_once_flow.open_view_once, self),
        )
        self._session = SessionController(backend, self._resources._backend_lock, self._lifecycle)
        self._controllers = Controllers(
            session=self._session,
            ui=ui,
            resources=self._resources,
            conversation_state=self._conversation_state,
            selection_state=self._selection_state,
            composer_state=self._composer_state,
            lifecycle=self._lifecycle,
            media_state=self._media_state,
            viewport_state=self._viewport_state,
            history_state=self._history_state,
            downloads=self._downloads,
            playback_state=self._playback_state,
            thumbnails=self._thumbnails,
        )

    HISTORY_KEY_THROTTLE = 0.4
    _compute_widget_keys = staticmethod(compute_widget_keys)

    def compose(self) -> ComposeResult:
        inbox_heading = "INBOX (DEMO)" if self._resources.demo else "INBOX"
        yield Horizontal(
            Vertical(
                Horizontal(
                    Static(Text(inbox_heading, style="bold"), id="inbox-heading"),
                    Static(Text("0"), id="inbox-count"),
                    id="inbox-meta",
                ),
                SearchInput(placeholder="Search conversations", id="search"),
                InboxListView(id="inbox"),
                id="inbox-pane",
            ),
            Vertical(
                Static(Text("No conversation open"), id="chat-title"),
                Static(Text(""), id="history-status", markup=False),
                ConversationView(id="conversation"),
                NewMessagesButton(),
                Static(Text(""), id="reply-bar", markup=False),
                StagingStrip(id="staging-strip"),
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
        self._lifecycle.ui_ready = True
        self._lifecycle.width = self.size.width
        self._controllers.conversation._render_welcome()
        self._apply_responsive()
        self.query_one("#inbox", ListView).focus()
        gc_tune.install()
        self.run_worker(
            self._controllers.size_cache._initialize_media_size_cache(),
            name="m-tui-media-sizes",
            exclusive=False,
            exit_on_error=False,
        )
        # Paint the UI at once; the first refresh runs in a worker so a slow
        # backend start never delays the first paint.  Polling starts only
        # after that first refresh has finished.
        self._controllers.status._set_status("Connecting...", tone="busy", priority=1, force=True)
        self._lifecycle.first_refresh_running = True
        self.run_worker(
            self._controllers.refresh._first_refresh(),
            name="m-tui-first-refresh",
            exclusive=False,
            exit_on_error=False,
        )
        self.run_worker(
            run_off_ui(cleanup_stale_temp_dirs),
            name="m-tui-paste-cleanup",
            exclusive=False,
            exit_on_error=False,
        )
        if os.name == "nt" and not self.is_headless and self._resources._win_ctrl_v_timer is None:
            self._composer_state.win_ctrl_v_down = is_windows_ctrl_v_pressed()
            self._resources._win_ctrl_v_timer = self.set_interval(
                0.04, self._controllers.clipboard._poll_windows_ctrl_v
            )

    async def on_event(self, event: events.Event) -> None:
        # Every raw input event passes through here before being forwarded;
        # note it so idle-time GC collections never interrupt typing,
        # scrolling or clicks.
        if isinstance(event, (events.InputEvent, events.Paste)):
            gc_tune.note_input()
            self._lifecycle.last_activity_at = time.monotonic()
            self._lifecycle.idle_poll_skip = 0
        await super().on_event(event)

    def call_after_refresh(self, callback: Callable, *args, **kwargs) -> bool:
        """Prevent an already queued callback from touching a closing app."""

        def guarded():
            if getattr(self, "_shutting_down", False):
                return None
            return callback(*args, **kwargs)

        return super().call_after_refresh(guarded)

    def _mounted_conversation(self) -> ConversationView | None:
        if self._lifecycle.shutting_down:
            return None
        try:
            view = self.query_one("#conversation", ConversationView)
        except NoMatches:
            return None
        return view if view.is_mounted else None

    def _display(self, screen, renderable) -> None:
        """Briefly withhold inconsistent history frames, never indefinitely."""
        if self._history_state.history_paint_suppress:
            return
        if self._history_state.history_paint_releasing:
            super()._display(screen, renderable)
            return
        thread_id = self._conversation_state.selected_id
        if self._history_state.history_paint_pending:
            if self._controllers.history_paint._history_paint_bypass(screen, thread_id):
                self._controllers.history_paint._open_history_paint(screen, renderable)
                return
            if renderable is not None and thread_id in self._history_state.history_paint_pending:
                if self._controllers.history_paint._history_paint_consistent(
                    thread_id
                ) or self._controllers.history_paint._history_paint_hold_unreachable(thread_id):
                    self._controllers.history_paint._open_history_paint(screen, renderable)
                    return
                started = self._history_state.history_paint_started.setdefault(
                    thread_id, time.monotonic()
                )
                withheld = self._history_state.history_paint_withheld.get(thread_id, 0) + 1
                self._history_state.history_paint_withheld[thread_id] = withheld
                if (
                    withheld >= self.HISTORY_PAINT_MAX_WITHHELD
                    or time.monotonic() - started >= self.HISTORY_PAINT_MAX_SECONDS
                ):
                    self._controllers.history_paint._release_history_paints(refresh=True)
                    return
                self._controllers.history_paint._schedule_gated_history_paint(thread_id)
                return
        super()._display(screen, renderable)

    async def on_unmount(self) -> None:
        if self._lifecycle.shutting_down:
            return
        self._lifecycle.shutting_down = True
        self._lifecycle.ui_ready = False

        # No callback may outlive the widgets. Stop the complete registry,
        # not only the timers which happen to have named attributes here.
        for timer in list(self._timers):
            timer.stop()
        self._timers.clear()
        for name in (
            "_refresh_timer",
            "_gc_dirty_timer",
            "_malloc_trim_timer",
            "_window_trim_timer",
            "_media_box_timer",
            "_media_size_flush_timer",
            "_media_cull_timer",
            "_media_cull_max_timer",
            "_sixel_settle_timer",
            "_audio_timer",
            "_win_ctrl_v_timer",
        ):
            setattr(self, name, None)
        self._playback_state.sixel_fast_scroll = False
        _SIXEL_BAND_CACHE.clear()
        _SIXEL_PENDING_WAITERS.clear()
        _HALFCELL_STYLE_CACHE.clear()
        self._controllers.history_paint._clear_history_paint_state()
        self.workers.cancel_all()
        self._resources._image_prepare_workers.clear()
        self._resources._media_decode_workers.clear()
        self._resources._staging.clear_all()
        self._resources._thumbnail_workers.clear()
        if self._resources._malloc_trim_task is not None:
            self._resources._malloc_trim_task.cancel()
            self._resources._malloc_trim_task = None
        self._controllers.playback._stop_inline(restore=False)
        self._controllers.playback._stop_audio(restore=False)
        self._controllers.native_player._stop_native_mpv()
        self._controllers.native_player._stop_win_gdi_player()
        self._conversation_state.conversation_generation += 1
        self._conversation_state.message_generation += 1
        self._composer_state.send_generation += 1
        self._composer_state.transfer_generation += 1
        self._lifecycle.modal_generation += 1
        gc_tune.restore()

        try:
            await asyncio.wait_for(
                self._controllers.size_cache._flush_media_size_cache(), timeout=0.5
            )
        except (OSError, asyncio.TimeoutError):
            # The size cache is only an optimization; quitting must not wait
            # for a slow filesystem or a flush which was already in progress.
            pass
        async with self._resources._backend_lock:
            if self._lifecycle.close_started:
                return
            self._lifecycle.close_started = True
            try:
                await self._session.backend.close()
            except Exception as exc:
                self._resources.close_error = exc

    def on_resize(self, event: events.Resize) -> None:
        self._lifecycle.width = event.size.width
        if self._lifecycle.ui_ready:
            self._apply_responsive()
            self.call_after_refresh(self._apply_responsive)  # self.size is still the old one here
            player = self._resources._inline_player
            if player is not None and not player.stopped:
                self._playback_state.inline_resize_generation += 1
                generation = self._playback_state.inline_resize_generation
                self.call_after_refresh(
                    self._controllers.playback._restart_inline_after_resize,
                    player,
                    player.position(),
                    player.paused,
                    generation,
                )
            self._controllers.viewport._schedule_media_cull()

    def _apply_responsive(self) -> None:
        self.screen.set_class(self._lifecycle.width < self.NARROW_WIDTH, "narrow")
        self.screen.set_class(self.size.height <= 18, "short")
        self.screen.set_class(self.size.height <= self.TIGHT_HEIGHT, "tight")
        self.screen.set_class(self._conversation_state.selected_id is not None, "chat-open")
        if self._conversation_state.selected_id is not None and self._resources._staging.has_items(
            self._conversation_state.selected_id
        ):
            self._controllers.attachments._sync_staging_strip(preserve_pin=False)
        self._controllers.status._update_shortcuts()

    async def on_key(self, event: events.Key) -> None:
        """App-level keys for when the message area or nothing has focus (F)."""
        if self._lifecycle.shutting_down or self._lifecycle.modal_depth:
            return
        focused = self.focused
        if self._conversation_state.selected_id is None:
            return
        if (
            event.key == "enter"
            and (focused is None or isinstance(focused, ConversationView | ComposerInput))
            and self._controllers.composer._handle_composer_enter_key(event)
        ):
            return
        on_message_area = isinstance(focused, ConversationView)
        on_nothing = focused is None
        if not (on_message_area or on_nothing):
            return
        if event.key in _PASTE_KEYS:
            if self._controllers.clipboard._handle_ctrl_v(event):
                return
        if self._selection_state.message_cursor_id is not None:
            return
        if event.key == "up":
            event.stop()
            event.prevent_default()
            self._controllers.selection._select_latest_message()
            self._controllers.scroll._mark_user_scroll_intent(check_selection=False)
        elif event.key == "down":
            # Down with nothing selected returns to the composer (draft kept).
            event.stop()
            event.prevent_default()
            self._controllers.composer._save_draft()
            composer = self.query_one("#composer", Input)
            if not composer.disabled:
                composer.focus()
        elif (
            event.character is not None and event.character.isprintable() and event.character != "/"
        ):
            event.stop()
            event.prevent_default()
            composer = self.query_one("#composer", Input)
            if not composer.disabled:
                composer.focus()
                composer.insert_text_at_cursor(event.character)

    def action_focus_next(self) -> None:
        super().action_focus_next()
        if (
            self._screen_stack
            and not self._lifecycle.modal_depth
            and self.focused is not None
            and self.focused.id == "composer"
        ):
            self._controllers.navigation._clear_selection_on_user_composer_focus()

    def action_focus_previous(self) -> None:
        super().action_focus_previous()
        if (
            self._screen_stack
            and not self._lifecycle.modal_depth
            and self.focused is not None
            and self.focused.id == "composer"
        ):
            self._controllers.navigation._clear_selection_on_user_composer_focus()

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        if (
            self._lifecycle.shutting_down
            or not self._lifecycle.ui_ready
            or self._lifecycle.modal_depth
            or not self._screen_stack
        ):
            return
        self._controllers.status._update_shortcuts()

    def on_descendant_blur(self, event: events.DescendantBlur) -> None:
        if (
            self._lifecycle.shutting_down
            or not self._lifecycle.ui_ready
            or self._lifecycle.modal_depth
            or not self._screen_stack
        ):
            return
        self._controllers.status._update_shortcuts()

    def on_app_focus(self, event: events.AppFocus) -> None:
        self._lifecycle.app_focused = True
        if os.name == "nt":
            self._composer_state.win_ctrl_v_down = is_windows_ctrl_v_pressed()

    def on_app_blur(self, event: events.AppBlur) -> None:
        self._lifecycle.app_focused = False
        self._composer_state.win_ctrl_v_down = False

    def on_paste(self, event: events.Paste) -> None:
        if (
            self._lifecycle.shutting_down
            or self._lifecycle.modal_depth
            or self._conversation_state.selected_id is None
        ):
            return
        if not (isinstance(self.focused, ConversationView) or self.focused is None):
            return
        if self._controllers.clipboard._handle_paste_event(event.text):
            event.stop()
            event.prevent_default()

    async def on_list_view_selected(self, event: ListView.Selected) -> None:
        if event.list_view.id != "inbox":
            return
        item = event.item
        if not isinstance(item, ConversationItem):
            return
        if item.conversation_id not in {
            str(c.id) for c in self._conversation_state.visible_conversations
        }:
            return
        await self._controllers.conversation._open_conversation(item.conversation_id)

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        if event.list_view.id != "inbox":
            return
        if isinstance(event.item, ConversationItem):
            self._conversation_state.highlighted_id = event.item.conversation_id

    async def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "search":
            # Editing the query restarts the highlight at the first match.
            await self._controllers.inbox._rebuild_inbox(reset_highlight=True)
            return
        if event.input.id != "composer":
            return
        if (
            self._composer_state.pending_composer_values
            and event.value == self._composer_state.pending_composer_values[0]
        ):
            self._composer_state.pending_composer_values.pop(0)
            self._controllers.composer._refresh_meta_ai_hint()
            return
        composer = self.query_one("#composer", Input)
        if event.value != composer.value or self._conversation_state.selected_id is None:
            return
        if event.value:
            self._composer_state.drafts[self._conversation_state.selected_id] = event.value
        else:
            self._composer_state.drafts.pop(self._conversation_state.selected_id, None)
        self._controllers.composer._refresh_meta_ai_hint()

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "search":
            filtered = self._controllers.inbox._filtered_conversations()
            if not filtered:
                self._controllers.status._set_status(
                    "No conversation matches. Edit the search or press Ctrl+r.",
                    tone="error",
                    priority=2,
                    force=True,
                )
                return
            ids = [str(conversation.id) for conversation in filtered]
            # Enter opens the highlighted match, not always the first one.
            target = (
                self._conversation_state.highlighted_id
                if self._conversation_state.highlighted_id in ids
                else ids[0]
            )
            await self._controllers.conversation._open_conversation(target)
            return
        if event.input.id == "composer":
            if (
                self._composer_state.send_submission_active
                or self._composer_state.sending
                or self._composer_state.transferring
                or event.time < self._composer_state.send_submission_finished_at
            ):
                return
            self._composer_state.send_submission_active = True
            self._composer_state.sending = True
            thread_id = self._conversation_state.selected_id
            self.query_one("#composer", Input).disabled = True
            self.run_worker(
                self._controllers.composer._send_submission(thread_id),
                name="m-tui-send-submission",
                exclusive=False,
                exit_on_error=False,
            )

    def action_cycle_view_once(self) -> None:
        self._controllers.attachments.action_cycle_view_once()

    def action_latest(self) -> None:
        self._controllers.new_messages.action_latest()

    async def action_emoji(self) -> None:
        await self._controllers.message_actions.action_emoji()

    async def action_send_image(self) -> None:
        await self._controllers.attachments.action_send_image()

    async def action_send_file(self) -> None:
        await self._controllers.attachments.action_send_file()

    async def action_image(self) -> None:
        await self._controllers.attachments.action_image()

    async def action_file(self) -> None:
        await self._controllers.attachments.action_file()

    async def action_save_attachment(self) -> None:
        await self._controllers.attachments.action_save_attachment()

    async def action_save(self) -> None:
        await self._controllers.attachments.action_save()

    def action_search(self) -> None:
        self._controllers.inbox.action_search()

    def action_back(self) -> None:
        self._controllers.navigation.action_back()

    async def action_refresh(self) -> None:
        await self._controllers.refresh.action_refresh()

    # Existing widget callbacks and test-facing attributes share their owners.
    _drafts = binding("_composer_state", "drafts")
    _reply_drafts = binding("_composer_state", "reply_drafts")
    _reply_target = binding("_composer_state", "reply_target")
    _sending = binding("_composer_state", "sending")
    _transferring = binding("_composer_state", "transferring")
    _win_ctrl_v_down = binding("_composer_state", "win_ctrl_v_down")
    _open_save_destination = binding("_controllers.attachments", "_open_save_destination")
    _save_suggestion = binding("_controllers.attachments", "_save_suggestion")
    _stage_paths_for_thread = binding("_controllers.attachments", "_stage_paths_for_thread")
    _sync_staging_strip = binding("_controllers.attachments", "_sync_staging_strip")
    _handle_ctrl_v = binding("_controllers.clipboard", "_handle_ctrl_v")
    _handle_paste_event = binding("_controllers.clipboard", "_handle_paste_event")
    _poll_windows_ctrl_v = binding("_controllers.clipboard", "_poll_windows_ctrl_v")
    _clear_reply_target = binding("_controllers.composer", "_clear_reply_target")
    _handle_composer_empty_backspace = binding(
        "_controllers.composer", "_handle_composer_empty_backspace"
    )
    _handle_composer_enter_key = binding("_controllers.composer", "_handle_composer_enter_key")
    _handle_composer_tab = binding("_controllers.composer", "_handle_composer_tab")
    _save_draft = binding("_controllers.composer", "_save_draft")
    _update_reply_bar = binding("_controllers.composer", "_update_reply_bar")
    _load_messages = binding("_controllers.conversation", "_load_messages")
    _open_conversation = binding("_controllers.conversation", "_open_conversation")
    _do_load_media_image = binding("_controllers.decoder", "_do_load_media_image")
    _apply_history_hold = binding("_controllers.history", "_apply_history_hold")
    _capture_history_hold = binding("_controllers.history", "_capture_history_hold")
    _maybe_load_history_near_top = binding("_controllers.history", "_maybe_load_history_near_top")
    _on_history_layout_changed = binding("_controllers.history", "_on_history_layout_changed")
    _on_history_virtual_size_changed = binding(
        "_controllers.history", "_on_history_virtual_size_changed"
    )
    _trigger_history_load = binding("_controllers.history", "_trigger_history_load")
    _continue_gated_history_paint = binding(
        "_controllers.history_paint", "_continue_gated_history_paint"
    )
    _expire_gated_history_paint = binding(
        "_controllers.history_paint", "_expire_gated_history_paint"
    )
    _history_paint_consistent = binding("_controllers.history_paint", "_history_paint_consistent")
    _history_paint_hold_unreachable = binding(
        "_controllers.history_paint", "_history_paint_hold_unreachable"
    )
    _mark_history_paint_pending = binding(
        "_controllers.history_paint", "_mark_history_paint_pending"
    )
    _release_history_paints = binding("_controllers.history_paint", "_release_history_paints")
    _handle_search_move = binding("_controllers.inbox", "_handle_search_move")
    _rebuild_inbox = binding("_controllers.inbox", "_rebuild_inbox")
    _view_region = binding("_controllers.layout", "_view_region")
    _correct_media_box = binding("_controllers.media_layout", "_correct_media_box")
    _media_available_width = binding("_controllers.media_layout", "_media_available_width")
    _media_item_key = binding("_controllers.media_layout", "_media_item_key")
    _settle_media_boxes = binding("_controllers.media_layout", "_settle_media_boxes")
    _gc_note_widget_churn = binding("_controllers.memory", "_gc_note_widget_churn")
    _gc_on_dirty_timer = binding("_controllers.memory", "_gc_on_dirty_timer")
    _on_malloc_trim_timer = binding("_controllers.memory", "_on_malloc_trim_timer")
    _schedule_malloc_trim = binding("_controllers.memory", "_schedule_malloc_trim")
    _begin_reply = binding("_controllers.message_actions", "_begin_reply")
    _begin_unsend = binding("_controllers.message_actions", "_begin_unsend")
    _perform_message_action = binding("_controllers.message_actions", "_perform_message_action")
    _push_modal = binding("_controllers.message_actions", "_push_modal")
    _restore_action_focus = binding("_controllers.message_actions", "_restore_action_focus")
    _message_widget_for = binding("_controllers.messages", "_message_widget_for")
    _refresh_message_render = binding("_controllers.messages", "_refresh_message_render")
    _render_messages = binding("_controllers.messages", "_render_messages")
    _stop_win_gdi_player = binding("_controllers.native_player", "_stop_win_gdi_player")
    _clear_selection_on_user_composer_focus = binding(
        "_controllers.navigation", "_clear_selection_on_user_composer_focus"
    )
    _handle_message_click = binding("_controllers.navigation", "_handle_message_click")
    _handle_message_log_key = binding("_controllers.navigation", "_handle_message_log_key")
    _restore_composer_focus = binding("_controllers.navigation", "_restore_composer_focus")
    _jump_to_latest = binding("_controllers.new_messages", "_jump_to_latest")
    _pending_new_message_count = binding("_controllers.new_messages", "_pending_new_message_count")
    _audio_tick = binding("_controllers.playback", "_audio_tick")
    _handle_seek_pause = binding("_controllers.playback", "_handle_seek_pause")
    _handle_seek_requested = binding("_controllers.playback", "_handle_seek_requested")
    _play_video = binding("_controllers.playback", "_play_video")
    _play_video_fullscreen = binding("_controllers.playback", "_play_video_fullscreen")
    _refresh_inline_seek_bar = binding("_controllers.playback", "_refresh_inline_seek_bar")
    _start_inline_video = binding("_controllers.playback", "_start_inline_video")
    _stop_inline = binding("_controllers.playback", "_stop_inline")
    _sync_message_seek_bar = binding("_controllers.playback", "_sync_message_seek_bar")
    _media_display_for = binding("_controllers.presentation", "_media_display_for")
    _refresh_media_item = binding("_controllers.presentation", "_refresh_media_item")
    _update_media_widget = binding("_controllers.presentation", "_update_media_widget")
    _eligible_for_auto_download = binding("_controllers.queue", "_eligible_for_auto_download")
    _run_media_queue = binding("_controllers.queue", "_run_media_queue")
    _refresh_all = binding("_controllers.refresh", "_refresh_all")
    _refresh_conversations = binding("_controllers.refresh", "_refresh_conversations")
    _refresh_tick = binding("_controllers.refresh", "_refresh_tick")
    _index_reply_targets = binding("_controllers.reply_thumbnails", "_index_reply_targets")
    _mark_user_scroll_intent = binding("_controllers.scroll", "_mark_user_scroll_intent")
    _on_conversation_scroll = binding("_controllers.scroll", "_on_conversation_scroll")
    _scroll_to_end = binding("_controllers.scroll", "_scroll_to_end")
    _scroll_to_message = binding("_controllers.scroll", "_scroll_to_message")
    _capture_selection_scroll_anchor = binding(
        "_controllers.selection", "_capture_selection_scroll_anchor"
    )
    _clear_message_selection = binding("_controllers.selection", "_clear_message_selection")
    _clear_selection_after_user_scroll = binding(
        "_controllers.selection", "_clear_selection_after_user_scroll"
    )
    _handle_composer_up = binding("_controllers.selection", "_handle_composer_up")
    _jump_to_reply_target = binding("_controllers.selection", "_jump_to_reply_target")
    _message_for_cursor = binding("_controllers.selection", "_message_for_cursor")
    _move_album_selection = binding("_controllers.selection", "_move_album_selection")
    _move_message_selection = binding("_controllers.selection", "_move_message_selection")
    _select_latest_message = binding("_controllers.selection", "_select_latest_message")
    _selectable_message_ids = binding("_controllers.selection", "_selectable_message_ids")
    _selected_entry = binding("_controllers.selection", "_selected_entry")
    _send_attachment = binding("_controllers.send", "_send_attachment")
    _send_current = binding("_controllers.send", "_send_current")
    _ensure_started_locked = binding("_session", "_ensure_started_locked")
    _cache_key_for = binding("_controllers.size_cache", "_cache_key_for")
    _flush_media_size_cache = binding("_controllers.size_cache", "_flush_media_size_cache")
    _media_size_flush_fired = binding("_controllers.size_cache", "_media_size_flush_fired")
    _set_status = binding("_controllers.status", "_set_status")
    _update_shortcuts = binding("_controllers.status", "_update_shortcuts")
    _enter_sixel_fast_scroll = binding("_controllers.terminal_images", "_enter_sixel_fast_scroll")
    _finish_image_preparation = binding("_controllers.terminal_images", "_finish_image_preparation")
    _prepare_image_widget = binding("_controllers.terminal_images", "_prepare_image_widget")
    _transmit_prepared_tgp = binding("_controllers.terminal_images", "_transmit_prepared_tgp")
    _write_terminal = binding("_controllers.terminal_images", "_write_terminal")
    _media_viewer_closed = binding("_controllers.viewer", "_media_viewer_closed")
    _open_selected_media = binding("_controllers.viewer", "_open_selected_media")
    _media_cull_max_fired = binding("_controllers.viewport", "_media_cull_max_fired")
    _media_cull_timer_fired = binding("_controllers.viewport", "_media_cull_timer_fired")
    _recompute_media_wanted = binding("_controllers.viewport", "_recompute_media_wanted")
    _remember_media_cell_sizes = binding("_controllers.viewport", "_remember_media_cell_sizes")
    _schedule_media_cull = binding("_controllers.viewport", "_schedule_media_cull")
    _cancel_window_trim = binding("_controllers.window_controller", "_cancel_window_trim")
    _schedule_window_extension = binding(
        "_controllers.window_controller", "_schedule_window_extension"
    )
    _schedule_window_trim = binding("_controllers.window_controller", "_schedule_window_trim")
    _trim_message_window_if_idle = binding(
        "_controllers.window_controller", "_trim_message_window_if_idle"
    )
    _conversations = binding("_conversation_state", "conversations")
    _current_messages = binding("_conversation_state", "current_messages")
    _highlighted_id = binding("_conversation_state", "highlighted_id")
    _loading_messages = binding("_conversation_state", "loading_messages")
    _new_message_ids = binding("_conversation_state", "new_message_ids")
    _rendered_thread_id = binding("_conversation_state", "rendered_thread_id")
    _selected_id = binding("_conversation_state", "selected_id")
    _visible_conversations = binding("_conversation_state", "visible_conversations")
    _media_errors = binding("_downloads", "media_errors")
    _media_failed = binding("_downloads", "media_failed")
    _media_loading = binding("_downloads", "media_loading")
    _media_queue = binding("_downloads", "media_queue")
    _media_retry_pending = binding("_downloads", "media_retry_pending")
    _media_worker_paused = binding("_downloads", "media_worker_paused")
    _media_worker_running = binding("_downloads", "media_worker_running")
    _history_exhausted = binding("_history_state", "history_exhausted")
    _history_hold = binding("_history_state", "history_hold")
    _history_loading = binding("_history_state", "history_loading")
    _history_paint_pending = binding("_history_state", "history_paint_pending")
    _history_paint_scheduled = binding("_history_state", "history_paint_scheduled")
    _history_paint_started = binding("_history_state", "history_paint_started")
    _history_paint_withheld = binding("_history_state", "history_paint_withheld")
    _history_pin_deferred = binding("_history_state", "history_pin_deferred")
    _last_user_input_time = binding("_history_state", "last_user_input_time")
    _message_window = binding("_history_state", "message_window")
    _user_scroll_intent_at = binding("_history_state", "user_scroll_intent_at")
    _window_trim_token = binding("_history_state", "window_trim_token")
    _app_focused = binding("_lifecycle", "app_focused")
    _close_started = binding("_lifecycle", "close_started")
    _last_malloc_trim = binding("_lifecycle", "last_malloc_trim")
    _malloc_trim_pending = binding("_lifecycle", "malloc_trim_pending")
    _modal_depth = binding("_lifecycle", "modal_depth")
    _shutting_down = binding("_lifecycle", "shutting_down")
    _started = binding("_lifecycle", "started")
    _ui_ready = binding("_lifecycle", "ui_ready")
    _width = binding("_lifecycle", "width")
    _media_decode_box = binding("_media_state", "media_decode_box")
    _media_decoded_bytes = binding("_media_state", "media_decoded_bytes")
    _media_detected = binding("_media_state", "media_detected")
    _media_duration = binding("_media_state", "media_duration")
    _media_image_loading = binding("_media_state", "media_image_loading")
    _media_images = binding("_media_state", "media_images")
    _media_learned_sizes = binding("_media_state", "media_learned_sizes")
    _media_poster_images = binding("_media_state", "media_poster_images")
    _media_ready = binding("_media_state", "media_ready")
    _media_revalidating = binding("_media_state", "media_revalidating")
    _kitty_graphics = binding("_playback_state", "kitty_graphics")
    _media_viewer_widget = binding("_playback_state", "media_viewer_widget")
    _sixel_fast_scroll = binding("_playback_state", "sixel_fast_scroll")
    _audio_player = binding("_resources", "_audio_player")
    _audio_timer = binding("_resources", "_audio_timer")
    _backend_lock = binding("_resources", "_backend_lock")
    _clipboard_environ = binding("_resources", "_clipboard_environ")
    _clipboard_runner = binding("_resources", "_clipboard_runner")
    _clipboard_which = binding("_resources", "_clipboard_which")
    _gc_dirty_timer = binding("_resources", "_gc_dirty_timer")
    _history_paint_timers = binding("_resources", "_history_paint_timers")
    _inline_audio_output = binding("_resources", "_inline_audio_output")
    _inline_player = binding("_resources", "_inline_player")
    _malloc_trim_task = binding("_resources", "_malloc_trim_task")
    _malloc_trim_timer = binding("_resources", "_malloc_trim_timer")
    _media_box_timer = binding("_resources", "_media_box_timer")
    _media_cull_max_timer = binding("_resources", "_media_cull_max_timer")
    _media_cull_timer = binding("_resources", "_media_cull_timer")
    _media_groups = binding("_resources", "_media_groups")
    _media_size_flush_timer = binding("_resources", "_media_size_flush_timer")
    _message_widgets = binding("_resources", "_message_widgets")
    _refresh_timer = binding("_resources", "_refresh_timer")
    _staging = binding("_resources", "_staging")
    _win_gdi_player = binding("_resources", "_win_gdi_player")
    _window_trim_timer = binding("_resources", "_window_trim_timer")
    backend = binding("_session", "backend")
    close_error = binding("_resources", "close_error")
    demo = binding("_resources", "demo")
    _album_cursor = binding("_selection_state", "album_cursor")
    _message_cursor_id = binding("_selection_state", "message_cursor_id")
    _message_cursor_thread_id = binding("_selection_state", "message_cursor_thread_id")
    _reply_thumb_active = binding("_thumbnails", "reply_thumb_active")
    _reply_thumb_boxes = binding("_thumbnails", "reply_thumb_boxes")
    _reply_thumb_failed = binding("_thumbnails", "reply_thumb_failed")
    _reply_thumb_loading = binding("_thumbnails", "reply_thumb_loading")
    _reply_thumbs = binding("_thumbnails", "reply_thumbs")
    _media_active = binding("_viewport_state", "media_active")
    _media_active_widgets = binding("_viewport_state", "media_active_widgets")
    _media_cell_sizes = binding("_viewport_state", "media_cell_sizes")
    _media_manual_wanted = binding("_viewport_state", "media_manual_wanted")
    _media_manual_widgets = binding("_viewport_state", "media_manual_widgets")
    _media_wanted = binding("_viewport_state", "media_wanted")
    _pending_media_boxes = binding("_viewport_state", "pending_media_boxes")


__all__ = ["MessengerApp", "ConversationView", "MessageWidget"]
