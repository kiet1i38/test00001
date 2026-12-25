from __future__ import annotations

from typing import TYPE_CHECKING

from m_tui.media import (
    MAX_AUTO_DOWNLOAD_BYTES,
    extract_poster_frame,
    media_cache_path,
    poster_cache_path,
    run_off_ui,
    store_in_cache,
)
from m_tui.media_runtime.policy import (
    _MAX_MEDIA_DOWNLOAD_ATTEMPTS,
    _is_unknown_attachment_error,
)
from m_tui.models import Message
from m_tui.runtime import RuntimeResources
from m_tui.state.conversation import ConversationState
from m_tui.state.downloads import DownloadsState
from m_tui.state.lifecycle import LifecycleState
from m_tui.state.media import MediaState
from m_tui.state.thumbnails import ThumbnailsState
from m_tui.state.viewport import ViewportState
from m_tui.ui.ports import TextualPorts

if TYPE_CHECKING:
    from m_tui.media_runtime.decoder import DecoderController
    from m_tui.media_runtime.disk_cache import DiskCacheController
    from m_tui.media_runtime.presentation import PresentationController
    from m_tui.media_runtime.size_cache import SizeCacheController
    from m_tui.media_runtime.viewport import ViewportController
    from m_tui.rendering.messages import MessagesRenderer
    from m_tui.services.session import SessionController
    from m_tui.ui.status import StatusController


class QueueController:
    conversation_state: ConversationState
    decoder: DecoderController
    disk_cache: DiskCacheController
    downloads: DownloadsState
    lifecycle: LifecycleState
    media_state: MediaState
    messages: MessagesRenderer
    presentation: PresentationController
    resources: RuntimeResources
    session: SessionController
    size_cache: SizeCacheController
    status: StatusController
    thumbnails: ThumbnailsState
    ui: TextualPorts
    viewport: ViewportController
    viewport_state: ViewportState

    def _eligible_for_auto_download(self, message: Message) -> bool:
        if not message.attachment_id or message.unsent:
            return False
        kind = message.attachment_kind or "file"
        if kind not in {"image", "video", "audio"}:
            return False
        size = message.attachment_size
        if size and size > MAX_AUTO_DOWNLOAD_BYTES:
            return False
        return True

    def _enqueue_media_download(self, message: Message) -> None:
        thread_id = self.conversation_state.selected_id
        # A view-once photo only ever arrives through open_view_once(), never
        # as a picture the app fetches and caches.
        if thread_id is None or not message.attachment_id or message.view_once:
            return
        cache_key = self.size_cache._cache_key_for(message)
        if not self.viewport._media_key_wanted(cache_key):
            return
        if (
            cache_key in self.media_state.media_ready
            or cache_key in self.downloads.media_loading
            or cache_key in self.downloads.media_failed
        ):
            return
        if self.downloads.media_queue_thread != thread_id:
            self.downloads.media_queue.clear()
            self.downloads.media_queue_thread = thread_id
        entry = (thread_id, str(message.attachment_id), cache_key)
        if entry not in self.downloads.media_queue:
            self.downloads.media_queue.append(entry)
        if not self.downloads.media_worker_running:
            self.downloads.media_worker_running = True
            self.ui.run_worker(
                self._run_media_queue(),
                name="m-tui-media-queue",
                exclusive=False,
                exit_on_error=False,
            )

    async def _run_media_queue(self) -> None:
        """Process the media download queue one item at a time.

        keeps entries when a modal is open and resumes after;
        (6c) cleans up stale .downloading files; (6d) keeps bytes in cache
        but does not touch another chat's UI; (6e) no file reads on the UI
        thread.
        """
        try:
            while self.downloads.media_queue and not self.lifecycle.shutting_down:
                # If a modal is open, pause and keep entries.
                if self.lifecycle.modal_depth:
                    self.downloads.media_worker_paused = True
                    return
                self.downloads.media_worker_paused = False
                thread_id, attachment_id, cache_key = self.downloads.media_queue.pop(0)
                if self.lifecycle.shutting_down:
                    break
                if thread_id != self.conversation_state.selected_id:
                    continue
                if not self.viewport._media_key_wanted(cache_key):
                    continue
                if cache_key in self.media_state.media_ready:
                    continue
                message = next(
                    (
                        item
                        for item in self.conversation_state.current_messages
                        if str(item.attachment_id) == attachment_id and not item.unsent
                    ),
                    None,
                )
                if message is not None and media_cache_path(thread_id, attachment_id).exists():
                    self.disk_cache._try_load_from_disk_cache(message, cache_key, "image")
                    continue
                self.downloads.media_loading.add(cache_key)
                self.presentation._refresh_media_item(thread_id, cache_key)
                error: Exception | None = None
                try:
                    async with self.session.lock:
                        if (
                            self.lifecycle.shutting_down
                            or thread_id != self.conversation_state.selected_id
                            or not self.viewport._media_key_wanted(cache_key)
                        ):
                            continue
                        await self.session._ensure_started_locked()
                        self.downloads.media_download_attempts[cache_key] = (
                            self.downloads.media_download_attempts.get(cache_key, 0) + 1
                        )
                        target = media_cache_path(thread_id, attachment_id)
                        tmp = target.with_suffix(".downloading")
                        # Remove stale .downloading from a crash.
                        tmp.unlink(missing_ok=True)
                        await self.session.backend.download(thread_id, attachment_id, str(tmp))
                    # Read bytes off the UI thread.
                    data = await run_off_ui(lambda: tmp.read_bytes())
                    await run_off_ui(lambda: tmp.unlink(missing_ok=True))
                    # Check the message wasn't unsent during the download.
                    # If it was, discard the result entirely.
                    if thread_id == self.conversation_state.selected_id:
                        msg_still_valid = any(
                            m.attachment_id == attachment_id and not m.unsent
                            for m in self.conversation_state.current_messages
                        )
                        if not msg_still_valid:
                            # Message was unsent or removed during download.
                            continue
                    detected = await run_off_ui(self.ui.get_detect_media_kind(), data)
                    stored = await run_off_ui(store_in_cache, thread_id, attachment_id, data)
                    # Keep bytes in cache even if chat changed.
                    self.media_state.media_detected[cache_key] = detected
                    self.media_state.media_ready[cache_key] = stored
                    self.downloads.media_errors.pop(cache_key, None)
                    self.downloads.media_download_attempts.pop(cache_key, None)
                    self.downloads.media_retry_pending.pop(cache_key, None)
                    self.downloads.media_manual_retry.discard(cache_key)
                    if (
                        detected in {"gif", "video"}
                        and thread_id == self.conversation_state.selected_id
                        and self.viewport._media_key_wanted(cache_key)
                        and self.ui.ffmpeg_available()
                    ):
                        try:
                            duration = await run_off_ui(self.ui.get_probe_video_duration(), stored)
                            self.media_state.media_duration[cache_key] = duration
                            poster = poster_cache_path(thread_id, attachment_id)
                            await run_off_ui(extract_poster_frame, stored, poster)
                            self.media_state.media_poster[cache_key] = poster
                        except Exception:
                            # Poster/duration are nice-to-have; a failure
                            # here must never mark the download as failed.
                            pass
                    elif (
                        (
                            detected == "audio"
                            or (message is not None and (message.attachment_kind or "") == "audio")
                        )
                        and thread_id == self.conversation_state.selected_id
                        and self.viewport._media_key_wanted(cache_key)
                        and self.ui.ffmpeg_available()
                    ):
                        # Voice message: probe the duration only, never a poster.
                        try:
                            self.media_state.media_duration[cache_key] = await run_off_ui(
                                self.ui.get_probe_video_duration(), stored
                            )
                        except Exception:
                            pass
                    # Load only current, wanted media; old-chat results stay
                    # on disk without decoding or repainting the new chat.
                    # Audio and document files are never image-decoded.
                    message_kind = (message.attachment_kind or "") if message is not None else ""
                    if detected in {"image", "gif", "video"} or message_kind in {
                        "image",
                        "video",
                    }:
                        self.decoder._load_media_image_off_thread(
                            cache_key,
                            thread_id=thread_id,
                            attachment_id=attachment_id,
                        )
                except Exception as exc:
                    error = exc
                finally:
                    self.downloads.media_loading.discard(cache_key)
                if self.lifecycle.shutting_down:
                    break
                # Only touch UI if still on the same chat.
                if thread_id != self.conversation_state.selected_id:
                    continue
                if error is not None and cache_key not in self.media_state.media_ready:
                    reason = self.status._exception_text(error)
                    self.downloads.media_errors[cache_key] = reason
                    attempts = self.downloads.media_download_attempts.get(cache_key, 0)
                    if (
                        _is_unknown_attachment_error(error)
                        and attempts < _MAX_MEDIA_DOWNLOAD_ATTEMPTS
                    ):
                        self.downloads.media_retry_pending[cache_key] = (
                            thread_id,
                            attachment_id,
                        )
                        self.downloads.media_failed.discard(cache_key)
                    else:
                        self.downloads.media_retry_pending.pop(cache_key, None)
                        self.downloads.media_failed.add(cache_key)
                    if cache_key in self.downloads.media_manual_retry:
                        self.status._set_status(
                            f"Media download failed: {reason}",
                            tone="error",
                            priority=2,
                            force=True,
                        )
                        self.downloads.media_manual_retry.discard(cache_key)
                self.presentation._refresh_media_item(thread_id, cache_key)
        finally:
            self.downloads.media_worker_running = False
            # Resume if entries remain and no modal is open.
            if (
                self.downloads.media_queue
                and not self.lifecycle.shutting_down
                and not self.lifecycle.modal_depth
            ):
                self.downloads.media_worker_running = True
                self.ui.run_worker(
                    self._run_media_queue(),
                    name="m-tui-media-queue",
                    exclusive=False,
                    exit_on_error=False,
                )

    def _resume_media_queue(self) -> None:
        """Fix 6a: called when a modal closes to resume a paused queue."""
        if (
            self.downloads.media_queue
            and not self.downloads.media_worker_running
            and not self.lifecycle.shutting_down
            and not self.lifecycle.modal_depth
        ):
            self.downloads.media_worker_running = True
            self.ui.run_worker(
                self._run_media_queue(),
                name="m-tui-media-queue",
                exclusive=False,
                exit_on_error=False,
            )

    def _retry_pending_media_after_refresh(
        self,
        thread_id: str,
        messages: list[Message],
    ) -> None:
        """Requeue unknown attachments only after a later message refresh."""
        for cache_key, (pending_thread, attachment_id) in list(
            self.downloads.media_retry_pending.items()
        ):
            if pending_thread != thread_id:
                continue
            message = next(
                (
                    item
                    for item in messages
                    if str(item.attachment_id) == attachment_id and not item.unsent
                ),
                None,
            )
            if message is None:
                self.downloads.media_retry_pending.pop(cache_key, None)
                self.downloads.media_download_attempts.pop(cache_key, None)
                self.downloads.media_errors.pop(cache_key, None)
                self.downloads.media_manual_retry.discard(cache_key)
                continue
            self._enqueue_media_download(message)

    def _retry_media_download(self, message: Message) -> None:
        thread_id = self.conversation_state.selected_id
        # Same rule as _enqueue_media_download: a view-once photo is never
        # fetched through the media cache, not even on a manual retry.
        if thread_id is None or not message.attachment_id or message.view_once:
            return
        cache_key = self.size_cache._cache_key_for(message)
        self.viewport_state.media_manual_wanted.add(cache_key)
        self.media_state.media_poster_failed.discard(cache_key)
        self.thumbnails.reply_thumb_failed.discard(cache_key)
        widget = self.messages._message_widget_for(message)
        if widget is not None:
            self.viewport_state.media_manual_widgets.add(widget.widget_key)
        if (
            cache_key in self.downloads.media_failed
            or cache_key in self.downloads.media_retry_pending
        ):
            self.downloads.media_download_attempts[cache_key] = 0
        self.downloads.media_manual_retry.add(cache_key)
        self.downloads.media_errors.pop(cache_key, None)
        self.downloads.media_retry_pending.pop(cache_key, None)
        self.downloads.media_failed.discard(cache_key)
        if cache_key not in self.media_state.media_ready:
            self.disk_cache._try_load_from_disk_cache(
                message, cache_key, message.attachment_kind or "file"
            )
        if cache_key not in self.media_state.media_ready:
            self._enqueue_media_download(message)
        self.presentation._refresh_media_item(thread_id, cache_key)
        self.viewport._schedule_media_cull()
