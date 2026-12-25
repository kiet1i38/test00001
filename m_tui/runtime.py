from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

from textual.geometry import Offset
from textual.timer import Timer

from m_tui.audio_player import AudioPlayer
from m_tui.inline_video import InlineVideoController
from m_tui.media import MediaSizeCache, media_cache_dir
from m_tui.media_group import MediaGroup
from m_tui.staging import StagingStore
from m_tui.ui.widgets.message import MessageWidget


class RuntimeResources:
    """Per-session live handles, owned and closed by MessengerApp."""

    def __init__(
        self,
        *,
        demo: bool = False,
        inline_audio_output: str | None = None,
    ) -> None:
        self.demo = demo
        self._inline_audio_output = (
            inline_audio_output
            if inline_audio_output is not None
            else os.environ.get("M_TUI_INLINE_AUDIO_OUTPUT")
        )
        self.close_error: Exception | None = None
        self._backend_lock = asyncio.Lock()
        self._inbox_lock = asyncio.Lock()
        self._staging = StagingStore()
        self._clipboard_runner = None
        self._clipboard_environ = None
        self._clipboard_which = None
        self._win_ctrl_v_timer: Timer | None = None
        self._thumbnail_workers: dict[int, object] = {}
        self._refresh_timer: Timer | None = None
        self._gc_dirty_timer: Timer | None = None
        self._decode_slots = asyncio.Semaphore(2)
        self._malloc_trim_task: asyncio.Task | None = None
        self._malloc_trim_timer: Timer | None = None
        self._media_size_cache = MediaSizeCache(media_cache_dir())
        self._media_size_flush_timer: Timer | None = None
        self._media_size_flush_lock = asyncio.Lock()
        self._media_box_timer: Timer | None = None
        self._image_prepare_workers: dict[tuple[int, int], object] = {}
        self._history_paint_timers: dict[str, Timer] = {}
        self._message_widgets: dict[tuple[str, str, int], MessageWidget] = {}
        self._media_groups: list[MediaGroup] = []
        self._window_trim_timer: Timer | None = None
        self._media_viewer_resume_inline: tuple | None = None
        self._media_viewer_scroll: Offset | None = None
        self._media_viewer_focus: object | None = None
        self._media_cull_timer: Timer | None = None
        self._media_cull_max_timer: Timer | None = None
        self._media_decode_workers: dict[str, object] = {}
        self._sixel_settle_timer: Timer | None = None
        self._inline_player: InlineVideoController | None = None
        self._inline_pending_resize: tuple | None = None
        self._audio_player: AudioPlayer | None = None
        self._audio_timer: Timer | None = None
        self._native_mpv_proc: subprocess.Popen[bytes] | None = None
        self._native_mpv_conf_dir: Path | None = None
        self._native_mpv_task: asyncio.Task[None] | None = None
        self._win_gdi_player: object | None = None
