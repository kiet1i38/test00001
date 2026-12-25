"""Late reads and operations on the live Textual screen and terminal."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from textual.geometry import Size
from textual.widget import Widget


class CachePorts(Protocol):
    get_MAX_DECODED_IMAGE_BYTES: Callable[[], int]


class MemoryPorts(Protocol):
    MALLOC_TRIM_INTERVAL: Callable[[], float]
    get_malloc_trim: Callable[[], Callable[[], object]]
    set_timer: Callable


@dataclass(slots=True)
class TextualPorts:
    AUTO_REFRESH_SECONDS: Callable
    HISTORY_KEY_THROTTLE: Callable
    HISTORY_PAINT_MAX_SECONDS: Callable
    MALLOC_TRIM_INTERVAL: Callable[[], float]
    MESSAGE_WINDOW_GROW: Callable
    MESSAGE_WINDOW_IDLE_SECONDS: Callable
    MESSAGE_WINDOW_MINIMUM: Callable
    MESSAGE_WINDOW_TRIM_TARGET: Callable
    MESSAGE_WINDOW_TRIM_THRESHOLD: Callable
    NARROW_WIDTH: Callable[[], int]
    NEW_MESSAGE_ID_LIMIT: Callable
    _MAX_REPLY_THUMBS: Callable
    _background_screens: Callable
    _display: Callable
    _mounted_conversation: Callable
    _screen_stack: Callable
    batch_update: Callable
    call_after_refresh: Callable
    call_later: Callable
    clipboard: Callable[[], str]
    copy_to_clipboard: Callable
    display: Callable
    driver: Callable
    focused: Callable[[], Widget | None]
    get_MAX_DECODED_IMAGE_BYTES: Callable[[], int]
    get_detect_media_kind: Callable
    ffmpeg_available: Callable[[], bool]
    is_windows_ctrl_v_pressed: Callable[[], bool]
    is_windows_terminal_foreground: Callable[[], bool]
    get_load_display_image: Callable
    get_malloc_trim: Callable[[], Callable[[], object]]
    mpv_available: Callable[[], bool]
    get_prepare_image_renderable: Callable
    get_probe_video_duration: Callable
    windows_clipboard_has_non_text_media: Callable
    inline_player: Callable
    install_cleanup: Callable
    is_headless: Callable[[], bool]
    push_screen: Callable
    query_one: Callable
    refresh: Callable
    run_worker: Callable
    screen: Callable
    set_interval: Callable
    set_timer: Callable
    size: Callable[[], Size]
    suspend: Callable
    view_once: Callable
