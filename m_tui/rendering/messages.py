from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from rich.text import Text
from textual.widget import Widget
from textual.widgets import Static

from m_tui.media import media_cache_key
from m_tui.media_group import (
    TILE_DEFAULT_WIDTH,
    TILE_HEIGHT,
    MediaGroup,
    TileSpec,
    compute_media_groups,
    group_counter_text,
)
from m_tui.message_times import MessageTiming, local_time_text, message_timings
from m_tui.message_window import (
    WindowSlice,
    grow_window,
    reconcile_window,
    trim_window,
    units_for_window,
)
from m_tui.models import Message
from m_tui.rendering.widget_keys import compute_widget_keys
from m_tui.runtime import RuntimeResources
from m_tui.state.conversation import ConversationState
from m_tui.state.history import HistoryState
from m_tui.state.lifecycle import LifecycleState
from m_tui.state.selection import SelectionState
from m_tui.ui.ports import TextualPorts
from m_tui.ui.widgets.conversation import ConversationView
from m_tui.ui.widgets.message import MessageWidget

if TYPE_CHECKING:
    from m_tui.controllers.composer import ComposerController
    from m_tui.controllers.history import HistoryController
    from m_tui.controllers.history_paint import HistoryPaintController
    from m_tui.controllers.navigation import NavigationController
    from m_tui.controllers.playback import PlaybackController
    from m_tui.controllers.scroll import ScrollController
    from m_tui.controllers.selection import SelectionController
    from m_tui.media_runtime.presentation import PresentationController
    from m_tui.media_runtime.reply_thumbnails import ReplyThumbnailsController
    from m_tui.media_runtime.viewport import ViewportController
    from m_tui.rendering.layout import LayoutRenderer
    from m_tui.ui.status import StatusController


@dataclass(kw_only=True, eq=False, repr=False)
class MessagesRenderer:
    composer: ComposerController = field(init=False)
    conversation_state: ConversationState
    history: HistoryController
    history_paint: HistoryPaintController
    history_state: HistoryState
    layout: LayoutRenderer
    lifecycle: LifecycleState
    navigation: NavigationController = field(init=False)
    playback: PlaybackController
    presentation: PresentationController
    reply_thumbnails: ReplyThumbnailsController
    resources: RuntimeResources
    scroll: ScrollController
    selection: SelectionController
    selection_state: SelectionState
    status: StatusController
    ui: TextualPorts
    viewport: ViewportController

    def _refresh_message_render(self, *, force: bool = False) -> None:
        thread_id = self.conversation_state.selected_id
        if thread_id is not None and self.conversation_state.rendered_thread_id == thread_id:
            self._render_messages(
                thread_id,
                self.conversation_state.current_messages,
                preserve_scroll=True,
                force=force,
            )
        self.status._update_shortcuts()

    def _refresh_selection_render(self, previous_cursor_id: str | None) -> None:
        """Repaint only selection-affected rows and their media groups."""
        thread_id = self.conversation_state.selected_id
        cursor_id = (
            self.selection_state.message_cursor_id
            if self.selection_state.message_cursor_thread_id == thread_id
            else None
        )
        affected_ids = {previous_cursor_id, cursor_id}
        entries = compute_widget_keys(self.conversation_state.current_messages)
        units = compute_media_groups(entries)
        groups: set[MediaGroup] = set()
        for unit in units:
            if not any(str(entries[index][0].id) in affected_ids for index in unit):
                continue
            for index in unit:
                key = entries[index][1]
                widget = self.resources._message_widgets.get(key)
                if widget is None:
                    continue
                if isinstance(widget.parent, MediaGroup):
                    groups.add(widget.parent)
                else:
                    self._update_single(entries, index, cursor_id)
        for group in groups:
            self._reapply_group(group)
        self.selection_state.rendered_cursor_id = cursor_id
        self.status._update_shortcuts()

    def _message_widget_for(self, message: Message) -> MessageWidget | None:
        for key, widget in self.resources._message_widgets.items():
            if key[0] == str(message.id) and key[1] == str(message.attachment_id):
                if widget.message is message or widget.message == message:
                    return widget
        return None

    def _render_messages(
        self,
        thread_id: str,
        messages: list[Message],
        *,
        preserve_scroll: bool = False,
        force: bool = False,
        window_grow: int = 0,
        window_ensure: tuple[str, str, int] | None = None,
        window_trim: bool = False,
    ) -> None:
        if self.ui._mounted_conversation() is None:
            return
        selection_lost = False
        cursor_id = (
            self.selection_state.message_cursor_id
            if self.selection_state.message_cursor_thread_id == thread_id
            else None
        )
        if self.selection_state.message_cursor_thread_id is not None and cursor_id is None:
            self.selection._clear_message_selection()
            selection_lost = True
        elif cursor_id is not None and not any(m.id == cursor_id for m in messages):
            self.selection._clear_message_selection()
            cursor_id = None
            selection_lost = True
        same_thread = self.conversation_state.rendered_thread_id == thread_id
        if (
            not force
            and not (window_grow or window_ensure is not None or window_trim)
            and same_thread
            and messages == self.conversation_state.current_messages
            and cursor_id == self.selection_state.rendered_cursor_id
        ):
            # Even on an early return, a history hold must be re-applied:
            # photos loading above change virtual_size without a render.
            if thread_id in self.history_state.history_hold:
                self.ui.call_after_refresh(self.history._apply_history_hold, thread_id)
            return
        if (
            not force
            and not (window_grow or window_ensure is not None or window_trim)
            and not selection_lost
            and same_thread
            and cursor_id == self.selection_state.rendered_cursor_id
            and self._append_plain_messages(
                thread_id, messages, cursor_id, preserve_scroll=preserve_scroll
            )
        ):
            return
        # Widgets are built before _current_messages is assigned, so the
        # reply target index must be ready here.
        self.reply_thumbnails._index_reply_targets(messages)
        view = self.ui.query_one("#conversation", ConversationView)
        scroll_offset = view.scroll_offset if preserve_scroll and same_thread else None
        # detect if user is at the bottom before re-render.  Exact test:
        # a 2-row tolerance would match one wheel notch and snap back.
        was_at_bottom = False
        if same_thread and preserve_scroll:
            was_at_bottom = not self.selection._selection_owns_scroll() and (
                view.is_pinned or view.scroll_offset.y >= view.max_scroll_y
            )

        if thread_id in self.history_state.history_hold:
            self.history_paint._mark_history_paint_pending(thread_id)
        full_keys, window, entries, timings, units, desired_keys = self._plan_window(
            messages, same_thread, view, window_trim, window_ensure, window_grow
        )
        player = self.resources._inline_player
        if player is not None and (
            not same_thread
            or not any(
                key[0] == player.message_id
                and media_cache_key(thread_id, key[1]) == player.cache_key
                for key in full_keys
            )
        ):
            self.playback._stop_inline()
        audio = self.resources._audio_player
        if audio is not None and (
            not same_thread
            or not any(
                key[0] == audio.message_id and media_cache_key(thread_id, key[1]) == audio.cache_key
                for key in full_keys
            )
        ):
            self.playback._stop_audio(restore=False)

        if not same_thread:
            self.resources._message_widgets.clear()
            self.resources._media_groups.clear()
            view.remove_children()
            if not messages:
                view.mount(Static(Text("No messages yet. Say hello.", style="#86aeb2")))

        desired_mode, unit_of_key, matched = self._plan_groups(entries, units, same_thread)
        if same_thread:
            used = {id(group) for group in matched.values()}
            # Drop groups that no longer match any desired group.
            for group in list(self.resources._media_groups):
                if id(group) in used:
                    continue
                for key in group.tile_keys:
                    widget = self.resources._message_widgets.pop(key, None)
                    if widget is not None:
                        widget.remove()
                group.tile_keys = []
                group.tiles.clear()
                group.remove()
            self.resources._media_groups = [
                g for g in self.resources._media_groups if id(g) in used
            ]

            # Remove stale widgets and widgets in the wrong mode or parent.
            for key, widget in list(self.resources._message_widgets.items()):
                mode = desired_mode.get(key)
                if mode is None:
                    self.resources._message_widgets.pop(key, None)
                    widget.remove()
                    continue
                parent_group = widget.parent if isinstance(widget.parent, MediaGroup) else None
                if mode == "single" and parent_group is not None:
                    self.resources._message_widgets.pop(key, None)
                    if key in parent_group.tile_keys:
                        parent_group.tile_keys.remove(key)
                    parent_group.tiles.pop(key, None)
                    widget.remove()
                elif mode == "tile":
                    group = matched.get(unit_of_key[key])
                    if parent_group is not group:
                        self.resources._message_widgets.pop(key, None)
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

        ordered_tops: list[Widget] = []
        pending_groups: list[tuple[MediaGroup, list[int]]] = []
        for unit_index, unit in enumerate(units):
            if len(unit) >= 2:
                group = matched.get(unit_index)
                if group is None:
                    group = MediaGroup()
                    self.resources._media_groups.append(group)
                top: Widget = group
                pending_groups.append((group, unit))
            else:
                top = self._update_single(entries, unit[0], cursor_id, timings[unit[0]])
            ordered_tops.append(top)

        new_tops = [top for top in ordered_tops if top.parent is not view]
        with self.ui.batch_update():
            if new_tops:
                view.mount(*new_tops)
            ordered_top_ids = {id(top) for top in ordered_tops}
            current_tops = [child for child in view.children if id(child) in ordered_top_ids]
            if current_tops != ordered_tops and ordered_tops:
                last = ordered_tops[-1]
                if view.children and view.children[-1] is not last:
                    view.move_child(last, after=view.children[-1])
                anchor = last
                for top in reversed(ordered_tops[:-1]):
                    view.move_child(top, before=anchor)
                    anchor = top
            # Fill groups only after they are mounted: mounting first makes
            # is_attached true synchronously, so applies never run stale.
            for group, unit in pending_groups:
                self._apply_group(group, thread_id, entries, unit, cursor_id, view, timings)

        # Keep diagnostic and navigation iteration in visual order without
        # replacing any widget or group instance.
        if list(self.resources._message_widgets) != desired_keys:
            ordered_widgets = [
                (key, self.resources._message_widgets[key])
                for key in desired_keys
                if key in self.resources._message_widgets
            ]
            self.resources._message_widgets.clear()
            self.resources._message_widgets.update(ordered_widgets)
        self.resources._media_groups[:] = [group for group, _unit in pending_groups]
        self.history_state.message_window = window
        self.conversation_state.current_messages = list(messages)
        self.conversation_state.rendered_thread_id = thread_id
        self.selection_state.rendered_cursor_id = cursor_id
        self.status._update_shortcuts()
        self.history._update_history_status()
        if selection_lost:
            if view.has_focus or (
                self.conversation_state.selected_id is not None and self.ui.focused() is None
            ):
                self.ui.call_after_refresh(self.navigation._restore_composer_focus, thread_id)
        self._restore_render_scroll(thread_id, scroll_offset, was_at_bottom)

    def _plan_window(self, messages, same_thread, view, window_trim, window_ensure, window_grow):
        full_entries = compute_widget_keys(messages)
        full_units = compute_media_groups(full_entries)
        full_keys = [key for _, key, _, _ in full_entries]
        previous_window = (
            self.history_state.message_window if same_thread else WindowSlice(0, 0, ())
        )
        viewport_rows = (
            view.scrollable_content_region.height
            or view.content_region.height
            or view.size.height
            or 24
        )
        if window_trim:
            window = trim_window(
                full_keys,
                full_units,
                previous_window,
                target=self.ui.MESSAGE_WINDOW_TRIM_TARGET(),
                threshold=self.ui.MESSAGE_WINDOW_TRIM_THRESHOLD(),
                minimum=self.ui.MESSAGE_WINDOW_MINIMUM(),
                viewport_rows=viewport_rows,
            )
        elif window_grow or window_ensure is not None:
            window = grow_window(
                full_keys,
                full_units,
                previous_window,
                amount=window_grow,
                ensure=window_ensure,
                minimum=self.ui.MESSAGE_WINDOW_MINIMUM(),
                viewport_rows=viewport_rows,
            )
        else:
            window = reconcile_window(
                full_keys,
                full_units,
                previous_window,
                minimum=self.ui.MESSAGE_WINDOW_MINIMUM(),
                viewport_rows=viewport_rows,
            )
        entries = full_entries[window.start : window.end]
        context_start = max(0, window.start - 1)
        slice_timings = message_timings(list(messages[context_start : window.end]))
        timings = slice_timings[window.start - context_start :]
        units = [
            [entry_index - window.start for entry_index in unit]
            for unit in units_for_window(full_units, window)
        ]
        desired_keys = [key for _, key, _, _ in entries]
        return full_keys, window, entries, timings, units, desired_keys

    def _plan_groups(self, entries, units, same_thread: bool):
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
        used: set[int] = set()
        if same_thread:
            for unit_index in group_units:
                keys = {entries[i][1] for i in units[unit_index]}
                best: MediaGroup | None = None
                best_overlap = 0
                for group in self.resources._media_groups:
                    if id(group) in used:
                        continue
                    overlap = len(keys & set(group.tile_keys))
                    if overlap > best_overlap:
                        best, best_overlap = group, overlap
                if best is not None:
                    matched[unit_index] = best
                    used.add(id(best))
        return desired_mode, unit_of_key, matched

    def _restore_render_scroll(self, thread_id: str, scroll_offset, was_at_bottom: bool) -> None:
        if scroll_offset is None:
            self.ui.call_after_refresh(self.scroll._scroll_to_end, thread_id)
        elif was_at_bottom:
            # stay at bottom as pictures load and grow.
            self.ui.call_after_refresh(self.scroll._scroll_to_end, thread_id)
        elif thread_id in self.history_state.history_hold:
            # A history hold is active: keep the held widget at its row
            # instead of restoring the old offset (which would be wrong
            # after prepending, and again after photos load above).
            self.ui.call_after_refresh(self.history._apply_history_hold, thread_id)
        else:
            self.ui.call_after_refresh(
                self.scroll._restore_message_scroll, thread_id, scroll_offset
            )
        self.ui.call_after_refresh(self.viewport._schedule_media_cull)

    def _append_plain_messages(
        self,
        thread_id: str,
        messages: list[Message],
        cursor_id: str | None,
        *,
        preserve_scroll: bool,
    ) -> bool:
        """Mount only plain messages appended to an unchanged prefix."""
        old_messages = self.conversation_state.current_messages
        added = messages[len(old_messages) :]
        if (
            self.conversation_state.rendered_thread_id != thread_id
            or self.history_state.message_window.start > 0
            or len(self.history_state.message_window.keys) != len(old_messages)
            or thread_id in self.history_state.history_hold
            or not old_messages
            or not added
            or messages[: len(old_messages)] != old_messages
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

        view = self.ui.query_one("#conversation", ConversationView)
        scroll_offset = view.scroll_offset if preserve_scroll else None
        was_at_bottom = (
            preserve_scroll
            and not self.selection._selection_owns_scroll()
            and (view.is_pinned or view.scroll_offset.y >= view.max_scroll_y)
        )
        previous_top = view.children[-1] if view.children else None
        added_widgets: list[MessageWidget] = []
        added_timings = message_timings(messages[len(old_messages) - 1 :])[1:]
        for offset, message in enumerate(added):
            key = (str(message.id), "", 0)
            widget = self._build_message_widget(
                message, cursor_id, key, timing=added_timings[offset]
            )
            self.resources._message_widgets[key] = widget
            added_widgets.append(widget)
        with self.ui.batch_update():
            if previous_top is not None:
                view.mount(*added_widgets, after=previous_top)
            else:
                view.mount(*added_widgets, before=0)
        self.history_state.message_window = WindowSlice(
            0,
            len(messages),
            tuple(self.history_state.message_window.keys)
            + tuple(widget.widget_key for widget in added_widgets),
        )

        self.conversation_state.current_messages = list(messages)
        self.conversation_state.rendered_thread_id = thread_id
        self.selection_state.rendered_cursor_id = cursor_id
        self.status._update_shortcuts()
        self.history._update_history_status()
        if scroll_offset is None or was_at_bottom:
            self.ui.call_after_refresh(self.scroll._scroll_to_end, thread_id)
        elif thread_id in self.history_state.history_hold:
            self.ui.call_after_refresh(self.history._apply_history_hold, thread_id)
        else:
            self.ui.call_after_refresh(
                self.scroll._restore_message_scroll, thread_id, scroll_offset
            )
        if any(message.attachment_id for message in messages):
            self.ui.call_after_refresh(self.viewport._schedule_media_cull)
        return True

    def _update_single(
        self,
        entries: list[tuple[Message, tuple[str, str, int], int, int]],
        entry_index: int,
        cursor_id: str | None,
        timing: MessageTiming | None = None,
    ) -> MessageWidget:
        """Update or create the standalone widget for one entry."""
        msg, key, album_idx, album_size = entries[entry_index]
        media_text, media_image, media_kind, cell_size = (
            self.presentation._media_display_for_widget(msg, key)
        )
        selected = bool(msg.id) and str(msg.id) == cursor_id
        active_idx = self.selection_state.album_cursor.get(str(msg.id), 0)
        is_active = selected and album_idx == active_idx
        existing = self.resources._message_widgets.get(key)
        if existing is not None and not isinstance(existing.parent, MediaGroup):
            self.reply_thumbnails._sync_reply_row(existing, msg)
            existing.update(
                msg,
                selected=selected,
                album_index=album_idx,
                album_size=album_size,
                media_text=media_text,
                media_image=media_image,
                media_kind=media_kind,
                media_cell_size=cell_size,
                timing=timing,
            )
            existing.set_album_active(is_active)
            return existing
        widget = self._build_message_widget(
            msg, cursor_id, key, album_idx, album_size, timing=timing
        )
        widget.set_album_active(is_active)
        self.resources._message_widgets[key] = widget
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
        timings: list[MessageTiming] | None = None,
    ) -> None:
        """Recompute one group's tiles and apply them in place."""
        available = max(
            1, (view.content_region.width or view.size.width or self.lifecycle.width or 60) - 2
        )
        album_index = self.selection_state.album_cursor.get(cursor_id, 0) if cursor_id else 0
        specs: list[TileSpec] = []
        for entry_index in unit:
            msg, key, aidx, asize = entries[entry_index]
            media_text, media_image, media_kind, box = self.presentation._media_display_for_widget(
                msg, key, tile=True, available=available
            )
            selected = bool(msg.id) and str(msg.id) == cursor_id and aidx == album_index
            if box is None:
                box = (TILE_DEFAULT_WIDTH, TILE_HEIGHT)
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
        first_index = unit[0]
        first = entries[first_index][0]
        timing = (
            timings[first_index]
            if timings is not None
            else self._entry_timing(entries, first_index)
        )
        quote = None
        if first.reply_to is not None:
            quote = self.composer._reply_quote_text(first.reply_to)
        group.set_reply_thumb(self.reply_thumbnails._reply_thumb_for(first))
        group.apply(
            specs,
            header=self.layout._group_header_text(first, timing),
            quote=quote,
            counter=group_counter_text(specs),
            widgets=self.resources._message_widgets,
            make_tile=self._make_tile,
        )
        self.reply_thumbnails._push_reply_images(group, visible=group._reply_thumb_visible)

    def _reapply_group(self, group: MediaGroup) -> None:
        """Re-apply a group after its media state changed (load, cull, resize)."""
        thread_id = self.conversation_state.selected_id
        if (
            thread_id is None
            or self.conversation_state.rendered_thread_id != thread_id
            or self.ui._mounted_conversation() is None
        ):
            return
        entries = compute_widget_keys(self.conversation_state.current_messages)
        units = compute_media_groups(entries)
        keys = set(group.tile_keys)
        if not keys:
            return
        cursor_id = (
            self.selection_state.message_cursor_id
            if self.selection_state.message_cursor_thread_id == thread_id
            else None
        )
        view = self.ui._mounted_conversation()
        if view is None:
            return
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
        timing: MessageTiming | None = None,
    ) -> MessageWidget:
        media_text, media_image, media_kind, cell_size = (
            self.presentation._media_display_for_widget(message, widget_key)
        )
        active_album_idx = self.selection_state.album_cursor.get(str(message.id), 0)
        spec = self.reply_thumbnails._reply_thumb_for(message)
        reply_to = message.reply_to
        if timing is None:
            timing = MessageTiming(time_text=local_time_text(message.timestamp_ms))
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
            reply_thumb=spec,
            reply_text=(
                self.composer._reply_quote_text(reply_to) if reply_to is not None else None
            ),
            timing=timing,
        )

    @staticmethod
    def _entry_timing(
        entries: list[tuple[Message, tuple[str, str, int], int, int]],
        entry_index: int,
    ) -> MessageTiming:
        """Timing for one entry, using the row before it for day and run.

        Keep the first day's separator when an album refreshes during playback.
        """
        message = entries[entry_index][0]
        if entry_index == 0:
            return message_timings([message])[0]
        return message_timings([entries[entry_index - 1][0], message])[-1]
