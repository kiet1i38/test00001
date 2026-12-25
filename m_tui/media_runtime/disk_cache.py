from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from m_tui.media import (
    MediaError,
    extract_poster_frame,
    media_cache_path,
    poster_cache_path,
    run_off_ui,
)
from m_tui.models import Message
from m_tui.state.conversation import ConversationState
from m_tui.state.downloads import DownloadsState
from m_tui.state.media import MediaState
from m_tui.ui.ports import TextualPorts

if TYPE_CHECKING:
    from m_tui.media_runtime.decoder import DecoderController
    from m_tui.media_runtime.presentation import PresentationController
    from m_tui.media_runtime.viewport import ViewportController


@dataclass(kw_only=True, eq=False, repr=False)
class DiskCacheController:
    conversation_state: ConversationState
    decoder: DecoderController = field(init=False)
    downloads: DownloadsState
    media_state: MediaState
    presentation: PresentationController = field(init=False)
    ui: TextualPorts
    viewport: ViewportController = field(init=False)

    def _try_load_from_disk_cache(self, message: Message, cache_key: str, kind: str) -> None:
        """Reuse an existing cache file without any RPC, only when wanted."""
        thread_id = self.conversation_state.selected_id
        if thread_id is None or not self.viewport._media_key_wanted(cache_key):
            return
        path = media_cache_path(thread_id, str(message.attachment_id))
        if not path.exists():
            return
        try:
            path.touch()
        except OSError:
            pass
        self.media_state.media_ready[cache_key] = path
        self.media_state.media_revalidating.add(cache_key)
        self.ui.run_worker(
            self._revalidate_cached_media(thread_id, str(message.attachment_id), cache_key, path),
            name="m-tui-media-revalidate",
            exclusive=False,
            exit_on_error=False,
        )

    async def _revalidate_cached_media(
        self, thread_id: str, attachment_id: str, cache_key: str, path: Path
    ) -> None:
        """Revalidate a disk-cached file off-thread."""
        try:
            data = await run_off_ui(lambda: path.read_bytes())
            detected = await run_off_ui(self.ui.get_detect_media_kind(), data)
            self.media_state.media_detected[cache_key] = detected
            message = next(
                (
                    item
                    for item in self.conversation_state.current_messages
                    if str(item.attachment_id) == attachment_id and not item.unsent
                ),
                None,
            )
            message_kind = (message.attachment_kind or "") if message is not None else ""
            if (
                detected in {"gif", "video"}
                and thread_id == self.conversation_state.selected_id
                and self.viewport._media_key_wanted(cache_key)
                and self.ui.ffmpeg_available()
            ):
                try:
                    duration = await run_off_ui(self.ui.get_probe_video_duration(), path)
                    self.media_state.media_duration[cache_key] = duration
                    poster = poster_cache_path(thread_id, attachment_id)
                    if not poster.exists():
                        await run_off_ui(extract_poster_frame, path, poster)
                    self.media_state.media_poster[cache_key] = poster
                    poster.touch()
                except MediaError:
                    pass
            elif (
                (detected == "audio" or message_kind == "audio")
                and thread_id == self.conversation_state.selected_id
                and self.viewport._media_key_wanted(cache_key)
                and self.ui.ffmpeg_available()
            ):
                try:
                    self.media_state.media_duration[cache_key] = await run_off_ui(
                        self.ui.get_probe_video_duration(), path
                    )
                except MediaError:
                    pass
            if detected in {"image", "gif", "video"} or message_kind in {"image", "video"}:
                self.decoder._load_media_image_off_thread(
                    cache_key, thread_id=thread_id, attachment_id=attachment_id
                )
            self.presentation._refresh_media_item(thread_id, cache_key)
        except Exception:
            self.downloads.media_failed.add(cache_key)
            self.media_state.media_ready.pop(cache_key, None)
            self.presentation._refresh_media_item(thread_id, cache_key)
        finally:
            self.media_state.media_revalidating.discard(cache_key)
