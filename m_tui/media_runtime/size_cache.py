from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from PIL import Image as PILImage

from m_tui.media import media_cache_key, run_off_ui
from m_tui.media_size import UNKNOWN_MEDIA_PIXEL_SIZE
from m_tui.models import Message
from m_tui.runtime import RuntimeResources
from m_tui.state.conversation import ConversationState
from m_tui.state.lifecycle import LifecycleState
from m_tui.state.media import MediaState
from m_tui.ui.ports import TextualPorts

if TYPE_CHECKING:
    from m_tui.controllers.history import HistoryController
    from m_tui.controllers.history_paint import HistoryPaintController
    from m_tui.rendering.messages import MessagesRenderer


@dataclass(kw_only=True, eq=False, repr=False)
class SizeCacheController:
    conversation_state: ConversationState
    history: HistoryController = field(init=False)
    history_paint: HistoryPaintController
    lifecycle: LifecycleState
    media_state: MediaState
    messages: MessagesRenderer = field(init=False)
    resources: RuntimeResources
    ui: TextualPorts

    def _cache_key_for(self, message: Message) -> str:
        return media_cache_key(
            str(self.conversation_state.selected_id or ""), str(message.attachment_id)
        )

    async def _initialize_media_size_cache(self) -> None:
        """Load learned upright sizes off-thread before they are needed."""
        try:
            sizes = await run_off_ui(self.resources._media_size_cache.load)
        except Exception:
            sizes = {}
        if self.lifecycle.shutting_down:
            return
        self.media_state.media_size_cache_loaded = True
        self.media_state.media_learned_sizes.update(sizes)
        thread_id = self.conversation_state.selected_id
        if (
            not sizes
            or thread_id is None
            or self.conversation_state.rendered_thread_id != thread_id
        ):
            return
        view = self.ui._mounted_conversation()
        if view is None:
            return
        if not view.is_pinned:
            self.history._capture_history_hold(thread_id)
        self.history_paint._mark_history_paint_pending(thread_id)
        self.messages._render_messages(
            thread_id,
            self.conversation_state.current_messages,
            preserve_scroll=True,
            force=True,
        )

    def _schedule_media_size_flush(self) -> None:
        if self.lifecycle.shutting_down or self.resources._media_size_flush_timer is not None:
            return
        self.resources._media_size_flush_timer = self.ui.set_timer(
            0.75, self._media_size_flush_fired
        )

    def _media_size_flush_fired(self) -> None:
        self.resources._media_size_flush_timer = None
        if self.lifecycle.shutting_down:
            return
        if self.media_state.media_size_flush_running:
            self.resources._media_size_flush_timer = self.ui.set_timer(
                0.1, self._media_size_flush_fired
            )
            return
        self.media_state.media_size_flush_running = True
        self.ui.run_worker(
            self._flush_media_size_cache(),
            name="m-tui-media-size-flush",
            exclusive=False,
            exit_on_error=False,
        )

    async def _flush_media_size_cache(self) -> None:
        try:
            async with self.resources._media_size_flush_lock:
                await run_off_ui(self.resources._media_size_cache.flush)
        except OSError:
            # A cache directory can disappear or become read-only; sizes are
            # only an optimization and must never break the messenger.
            pass
        finally:
            self.media_state.media_size_flush_running = False

    def _learn_media_pixel_size(self, cache_key: str, pixel_size: tuple[int, int]) -> bool:
        """Learn an upright source size and debounce its persistent write."""
        width, height = (int(v) for v in pixel_size)
        changed = self.resources._media_size_cache.put(cache_key, width, height)
        self.media_state.media_learned_sizes.add(cache_key)
        if changed:
            self._schedule_media_size_flush()
        return changed

    def _media_pixel_size_for(
        self,
        message: Message,
        cache_key: str,
        media_image: object | None,
    ) -> tuple[int, int]:
        if cache_key in self.media_state.media_learned_sizes:
            learned = self.resources._media_size_cache.get(cache_key)
            if learned is not None:
                return learned
        if message.attachment_width > 0 and message.attachment_height > 0:
            return message.attachment_width, message.attachment_height
        if isinstance(media_image, PILImage.Image):
            return media_image.size
        return UNKNOWN_MEDIA_PIXEL_SIZE
