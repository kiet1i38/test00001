from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from textual.css.query import NoMatches
from textual.widgets import Input

from m_tui.actions import TransferDialog, display_path, downloads_folder, next_free_path
from m_tui.attachment_rows import (
    caption_attachment_name,
    format_size,
    safe_file_suggestion,
)
from m_tui.media import media_cache_key, media_cache_path, run_off_ui
from m_tui.media_group import compute_media_groups
from m_tui.models import Message
from m_tui.rendering.labels import _sent_view_once_text
from m_tui.rendering.widget_keys import compute_widget_keys
from m_tui.runtime import RuntimeResources
from m_tui.services.download import _download_path_taken, download
from m_tui.staging import (
    StagedAttachment,
    StagingStrip,
    load_thumbnail_image,
    next_view_once_mode,
)
from m_tui.state.composer import ComposerState
from m_tui.state.conversation import ConversationState
from m_tui.state.lifecycle import LifecycleState
from m_tui.state.media import MediaState
from m_tui.ui.ports import TextualPorts
from m_tui.ui.screens.attachment_picker import AttachmentPicker
from m_tui.ui.widgets.image import ImageWidget

if TYPE_CHECKING:
    from m_tui.controllers.conversation import ConversationController
    from m_tui.controllers.message_actions import MessageActionsController
    from m_tui.controllers.navigation import NavigationController
    from m_tui.controllers.scroll import ScrollController
    from m_tui.controllers.selection import SelectionController
    from m_tui.services.session import SessionController
    from m_tui.ui.status import StatusController


@dataclass(kw_only=True, eq=False, repr=False)
class AttachmentsController:
    composer_state: ComposerState
    conversation: ConversationController
    conversation_state: ConversationState
    lifecycle: LifecycleState
    media_state: MediaState
    message_actions: MessageActionsController
    navigation: NavigationController
    resources: RuntimeResources
    scroll: ScrollController
    selection: SelectionController
    upload: Callable[[str, str, bool], Awaitable[None]]
    session: SessionController
    status: StatusController
    ui: TextualPorts

    def _sync_staging_strip(self, *, preserve_pin: bool = True) -> None:
        if not self.lifecycle.ui_ready or self.lifecycle.shutting_down:
            return
        view = self.ui._mounted_conversation()
        was_pinned = bool(
            preserve_pin
            and view is not None
            and not self.selection._selection_owns_scroll()
            and (view.is_pinned or view.scroll_offset.y >= max(0, view.max_scroll_y))
        )
        strip = self.ui.query_one("#staging-strip", StagingStrip)
        items = self.resources._staging.items(self.conversation_state.selected_id)
        self.ui.screen().set_class(self.ui.size().height <= 18, "short")
        self.ui.screen().set_class(bool(items), "has-staged")
        compact = self.ui.size().height <= 18
        narrow = self.lifecycle.width < self.ui.NARROW_WIDTH()
        changed = strip.sync(
            items,
            image_widget_cls=ImageWidget,
            on_remove=self._on_staged_remove_clicked,
            on_cycle_view_once=self._on_staged_view_once_clicked,
            compact=compact,
            narrow=narrow,
            encrypted=self._view_once_chat_encrypted(),
            summary_budget=min(40, max(12, self.lifecycle.width - 4)),
        )
        if changed and was_pinned and self.conversation_state.selected_id is not None:
            self.ui.call_after_refresh(
                self.scroll._scroll_to_end, self.conversation_state.selected_id
            )
        self.status._update_shortcuts()

    def _schedule_staged_thumbnail(self, thread_id: str, item: StagedAttachment) -> None:
        if not item.has_thumbnail or item.thumbnail is not None or self.lifecycle.shutting_down:
            return
        if item.item_id in self.resources._thumbnail_workers:
            return
        self.resources._thumbnail_workers[item.item_id] = self.ui.run_worker(
            self._load_staged_thumbnail(thread_id, item.item_id, item.path),
            name=f"m-tui-staged-thumb-{item.item_id}",
            exclusive=False,
            exit_on_error=False,
        )

    async def _load_staged_thumbnail(self, thread_id: str, item_id: int, path: Path) -> None:
        try:
            async with self.resources._decode_slots:
                image = await run_off_ui(load_thumbnail_image, path)
            if self.lifecycle.shutting_down:
                if image is not None:
                    try:
                        image.close()
                    except Exception:
                        pass
                return
            stored = self.resources._staging.set_thumbnail(thread_id, item_id, image)
            if (
                stored
                and self.lifecycle.ui_ready
                and self.conversation_state.selected_id == thread_id
            ):
                try:
                    self.ui.query_one("#staging-strip", StagingStrip).update_item_thumbnail(
                        item_id, image
                    )
                except NoMatches:
                    pass
        finally:
            self.resources._thumbnail_workers.pop(item_id, None)

    def _stage_paths_for_thread(self, thread_id: str, paths: list[Path]) -> None:
        added, refusals = self.resources._staging.stage_paths(thread_id, paths)
        if added:
            composer = self.ui.query_one("#composer", Input)
            if not composer.disabled:
                composer.focus()
            self._sync_staging_strip(preserve_pin=True)
            for item in added:
                self._schedule_staged_thumbnail(thread_id, item)
        if added and refusals:
            self.status._set_status(
                f"Staged {len(added)} item(s); refused: {'; '.join(refusals)}",
                tone="error",
                priority=2,
                force=True,
            )
        elif refusals:
            self.status._set_status("; ".join(refusals), tone="error", priority=2, force=True)
        elif added:
            total = len(self.resources._staging.items(thread_id))
            if len(added) == 1 and total == 1:
                msg = f"Staged {added[0].display_name} ({format_size(added[0].size_bytes)})."
            else:
                msg = f"Staged {len(added)} item(s) ({total} total)."
            self.status._set_status(msg, tone="ok", priority=2, force=True)

    def _on_staged_remove_clicked(self, item_id: int) -> None:
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.composer_state.sending
            or self.composer_state.transferring
            or self.conversation_state.selected_id is None
        ):
            return
        removed = self.resources._staging.remove_item(self.conversation_state.selected_id, item_id)
        if removed is None:
            return
        self._sync_staging_strip(preserve_pin=False)
        self.status._set_status(
            f"Removed {removed.display_name} from staging.",
            priority=1,
            force=True,
        )
        composer = self.ui.query_one("#composer", Input)
        if not composer.disabled:
            composer.focus()

    def _view_once_chat_encrypted(self, thread_id: str | None = None) -> bool:
        """True when that chat is encrypted: view once works only there."""
        if thread_id is None:
            thread_id = self.conversation_state.selected_id
        conversation = self.conversation._conversation_for(thread_id)
        return conversation is not None and conversation.encrypted

    def _view_once_refusal(self, thread_id: str | None) -> str | None:
        """Return the refusal status for view-once changes, or None if allowed."""
        items = self.resources._staging.items(thread_id)
        if not items:
            return "F6 changes staged photos/videos before sending. Paste or use F3/F4."
        if not any(item.view_once_eligible for item in items):
            return "View once works for JPEG, PNG, WebP and MP4 only."
        if not self._view_once_chat_encrypted(thread_id):
            return "View once works only in encrypted chats."
        return None

    def action_cycle_view_once(self) -> None:
        """F6: cycle every eligible staged item to the next view-once mode."""
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.composer_state.sending
            or self.composer_state.transferring
        ):
            return
        thread_id = self.conversation_state.selected_id
        refusal = self._view_once_refusal(thread_id)
        if refusal is not None:
            self.status._set_status(refusal, tone="error", priority=2, force=True)
            return
        eligible = [
            item for item in self.resources._staging.items(thread_id) if item.view_once_eligible
        ]
        mode = next_view_once_mode(eligible[-1].view_once)
        for item in eligible:
            self.resources._staging.set_view_once_mode(thread_id, item.item_id, mode)
        self._sync_staging_strip(preserve_pin=False)

    def _on_staged_view_once_clicked(self, item_id: int) -> None:
        """Click on a chip's view label: cycle that one item's mode."""
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.composer_state.sending
            or self.composer_state.transferring
            or self.conversation_state.selected_id is None
        ):
            return
        thread_id = self.conversation_state.selected_id
        item = self.resources._staging.get_item(thread_id, item_id)
        if item is None or not item.view_once_eligible:
            return
        refusal = self._view_once_refusal(thread_id)
        if refusal is not None:
            self.status._set_status(refusal, tone="error", priority=2, force=True)
            return
        self.resources._staging.set_view_once_mode(
            thread_id, item_id, next_view_once_mode(item.view_once)
        )
        self._sync_staging_strip(preserve_pin=False)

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
        thread_id = self.message_actions._action_thread(f"F{3 if kind == 'image' else 4} {label}")
        if thread_id is None:
            return
        await self.message_actions._push_modal(
            TransferDialog(kind, self.conversation._title_for(thread_id)),
            thread_id,
            lambda path: self._upload_closed(thread_id, kind, path),
        )

    async def _upload_closed(self, thread_id: str, kind: str, path: str | None) -> None:
        label = "Image" if kind == "image" else "File"
        if path is None:
            self.status._set_status(f"{label} send cancelled; draft kept.", priority=2, force=True)
            self.ui.call_after_refresh(self.navigation._restore_composer_focus, thread_id)
            return
        await self.upload(thread_id, path, kind == "image")

    async def action_save_attachment(self) -> None:
        thread_id = self.message_actions._action_thread("F5 save")
        if thread_id is None:
            return
        if (
            self.conversation_state.rendered_thread_id != thread_id
            or self.conversation_state.loading_messages
        ):
            self.status._set_status(
                "Messages are still loading; try F5 again shortly.",
                tone="busy",
                priority=1,
                force=True,
            )
            return
        # With a message selected, F5 saves exactly that message's (or
        # tile's) attachment instead of opening the picker.
        selected_message = self.selection._message_for_cursor()
        sent_note = _sent_view_once_text(selected_message) if selected_message is not None else ""
        if sent_note:
            self.status._set_status(sent_note, tone="busy", priority=1, force=True)
            return
        if (
            selected_message is not None
            and selected_message.attachment_id
            and not selected_message.unsent
        ):
            entries = compute_widget_keys(self.conversation_state.current_messages)
            units = compute_media_groups(entries)
            selected = self.selection._selected_entry(entries, units)
            if selected is not None:
                selected_message = entries[selected[1]][0]
            if selected_message.attachment_id and not selected_message.unsent:
                await self._open_save_destination(thread_id, str(selected_message.attachment_id))
                return
        attachments = [m for m in self.conversation_state.current_messages if m.attachment_id]
        if not attachments:
            self.status._set_status(
                "No attachments in the current messages.", priority=1, force=True
            )
            return
        if len(attachments) == 1:
            await self._open_save_destination(thread_id, str(attachments[0].attachment_id))
            return
        await self.message_actions._push_modal(
            AttachmentPicker(attachments, self.conversation._title_for(thread_id)),
            thread_id,
            lambda result: self._attachment_chosen(thread_id, result),
        )

    async def action_save(self) -> None:
        await self.action_save_attachment()

    async def _attachment_chosen(self, thread_id: str, result: str | None) -> None:
        if result is None:
            self.status._set_status("Save cancelled; draft kept.", priority=2, force=True)
            self.ui.call_after_refresh(self.navigation._restore_composer_focus, thread_id)
            return
        if not any(m.attachment_id == result for m in self.conversation_state.current_messages):
            self.status._set_status(
                "That attachment is no longer current; refresh and try again.",
                tone="error",
                priority=2,
                force=True,
            )
            return
        await self._open_save_destination(thread_id, result)

    async def _save_suggestion(
        self,
        thread_id: str,
        attachment_id: str,
        message: Message | None,
    ) -> str:
        suggested = (
            safe_file_suggestion(caption_attachment_name(str(message.text)))
            if message is not None
            else None
        )
        if suggested:
            return suggested
        kind = (message.attachment_kind or "file") if message is not None else "file"
        cache_key = media_cache_key(thread_id, attachment_id)
        detected = self.media_state.media_detected.get(cache_key, "")
        path = self.media_state.media_ready.get(cache_key)
        if path is None:
            cached = media_cache_path(thread_id, attachment_id)
            path = cached if cached.exists() else None
        data = b""
        if path is not None:
            try:

                def read_prefix() -> bytes:
                    with path.open("rb") as stream:
                        return stream.read(32)

                data = await run_off_ui(read_prefix)
            except OSError:
                pass

        extension = ""
        if data.startswith(b"\xff\xd8\xff"):
            extension = ".jpg"
        elif data.startswith(b"\x89PNG\r\n\x1a\n"):
            extension = ".png"
        elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            extension = ".webp"
        elif data.startswith((b"GIF87a", b"GIF89a")):
            extension = ".gif"
        elif data[4:8] == b"ftyp":
            if kind == "audio" or detected == "audio":
                extension = ".m4a"
            elif data[8:12] == b"qt  ":
                extension = ".mov"
            else:
                extension = ".mp4"
        elif data.startswith(b"OggS"):
            extension = ".ogv" if kind == "video" else ".opus"
        elif data.startswith(b"fLaC"):
            extension = ".flac"
        elif data.startswith(b"ID3") or (
            len(data) >= 2 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0
        ):
            extension = ".mp3"
        elif data.startswith(b"RIFF") and data[8:12] == b"WAVE":
            extension = ".wav"
        elif data.startswith(b"\x1a\x45\xdf\xa3"):
            extension = ".webm"
        elif detected == "gif":
            extension = ".gif"
        elif detected == "image":
            extension = ".jpg"
        elif detected == "video":
            extension = ".mp4"
        elif detected == "audio":
            extension = ".m4a"
        if not extension:
            # No magic bytes and no known type: still name the attachment by
            # the kind we know it has.
            if kind == "image" or detected == "image":
                return "photo"
            if kind == "video" or detected == "video":
                return "video"
            if kind == "audio" or detected == "audio":
                return "voice"
            return "attachment"

        if extension == ".gif" and (detected == "gif" or data.startswith((b"GIF87a", b"GIF89a"))):
            base = "animation"
        elif kind == "image" or detected == "image":
            base = "photo"
        elif kind == "video" or detected == "video":
            base = "video"
        elif kind == "audio" or detected == "audio":
            base = "voice"
        else:
            base = "attachment"
        return safe_file_suggestion(base + extension) or "attachment"

    async def _open_save_destination(
        self,
        thread_id: str,
        attachment_id: str,
        *,
        suggested_path: Path | None = None,
        taken: bool = False,
    ) -> None:
        message = next(
            (
                m
                for m in self.conversation_state.current_messages
                if str(m.attachment_id) == str(attachment_id)
            ),
            None,
        )
        downloads = downloads_folder()
        if suggested_path is None:
            name = await self._save_suggestion(thread_id, attachment_id, message)
            suggested_path = downloads / name
        suggested_path = next_free_path(Path(os.path.abspath(os.path.expanduser(suggested_path))))
        note = f"That name is taken; press Enter to save as {suggested_path.name}" if taken else ""
        await self.message_actions._push_modal(
            TransferDialog(
                "save",
                self.conversation._title_for(thread_id),
                suggested_path=display_path(suggested_path),
                downloads_dir=downloads,
                note=note,
            ),
            thread_id,
            lambda path: self._download_closed(thread_id, attachment_id, path),
        )

    async def _download_closed(self, thread_id: str, attachment_id: str, path: str | None) -> None:
        if path is None:
            self.status._set_status("Save cancelled; draft kept.", priority=2, force=True)
            self.ui.call_after_refresh(self.navigation._restore_composer_focus, thread_id)
            return
        if not any(
            m.attachment_id == attachment_id for m in self.conversation_state.current_messages
        ):
            self.status._set_status(
                "That attachment is no longer current; refresh and try again.",
                tone="error",
                priority=2,
                force=True,
            )
            return
        await self._download_attachment(thread_id, attachment_id, path)

    async def _download_attachment(self, thread_id: str, attachment_id: str, path: str) -> None:
        if (
            self.lifecycle.shutting_down
            or self.lifecycle.modal_depth
            or self.conversation_state.selected_id != thread_id
            or self.composer_state.sending
            or self.composer_state.transferring
        ):
            return
        self.composer_state.transfer_generation += 1
        generation = self.composer_state.transfer_generation
        self.composer_state.transferring = True
        self.conversation._set_chat_chrome()
        self.status._set_status("Saving attachment...", tone="busy", priority=1, force=True)
        error: Exception | None = None
        retry_path: Path | None = None
        try:
            result = await download(
                self.session,
                thread_id,
                attachment_id,
                path,
                lambda: (
                    not self.lifecycle.shutting_down
                    and generation == self.composer_state.transfer_generation
                    and self.conversation_state.selected_id == thread_id
                ),
            )
            if result.cancelled:
                return
            exc = result.error
            if exc is not None:
                if _download_path_taken(exc, Path(path)):
                    retry_path = next_free_path(Path(path))
                else:
                    error = exc

            if (
                self.lifecycle.shutting_down
                or generation != self.composer_state.transfer_generation
                or self.conversation_state.selected_id != thread_id
            ):
                return
            if error is not None:
                self.status._set_status(
                    f"Save failed: {self.status._exception_text(error)}",
                    tone="error",
                    priority=2,
                    force=True,
                )
                return
            if retry_path is None:
                self.status._set_status(
                    f"Attachment saved to {path}", tone="ok", priority=2, force=True
                )
        finally:
            if generation == self.composer_state.transfer_generation:
                self.composer_state.transferring = False
                if self.lifecycle.ui_ready and not self.lifecycle.shutting_down:
                    self.conversation._set_chat_chrome()
                    self.ui.call_after_refresh(self.navigation._restore_composer_focus, thread_id)
        if (
            retry_path is not None
            and not self.lifecycle.shutting_down
            and self.conversation_state.selected_id == thread_id
        ):
            # The exclusive backend create won the race.  Ask before saving
            # under a new name; never retry the taken path automatically.
            await self._open_save_destination(
                thread_id,
                attachment_id,
                suggested_path=retry_path,
                taken=True,
            )
