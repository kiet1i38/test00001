"""Calculate the visible-first download order from measured row geometry."""

from collections.abc import Callable

from textual.geometry import Region

from m_tui.media import media_cache_key
from m_tui.models import Message
from m_tui.rendering.widget_keys import compute_widget_keys

from .policy import _MEDIA_WORK_WINDOW


def prioritize(
    thread_id: str,
    messages: list[Message],
    scroll_y: int,
    viewport_height: int,
    region_for: Callable[[tuple[str, str, int]], Region | None],
):
    viewport_bottom = scroll_y + viewport_height
    extended_top = scroll_y - 1.5 * viewport_height
    extended_bottom = scroll_y + 2.5 * viewport_height
    wanted_entries: list[tuple[int, float, float, int, Message, str, tuple[str, str, int]]] = []
    for index, (message, widget_key, _album_index, _album_size) in enumerate(
        compute_widget_keys(messages)
    ):
        if not message.attachment_id or message.unsent:
            continue
        if (message.attachment_kind or "file") not in {"image", "video", "audio"}:
            continue
        region = region_for(widget_key)
        if region is None:
            continue
        if region.height <= 0:
            continue
        if region.y >= extended_bottom or region.bottom <= extended_top:
            continue
        if region.y < viewport_bottom and region.bottom > scroll_y:
            distance = 0.0
        elif region.bottom <= scroll_y:
            distance = float(scroll_y - region.bottom)
        else:
            distance = float(region.y - viewport_bottom)
        center_distance = abs(region.y + region.height / 2 - (scroll_y + viewport_height / 2))
        cache_key = media_cache_key(thread_id, str(message.attachment_id))
        wanted_entries.append(
            (
                0 if distance == 0 else 1,
                distance,
                center_distance,
                index,
                message,
                cache_key,
                widget_key,
            )
        )
    wanted_entries.sort(key=lambda item: item[:4])
    active_entries = wanted_entries[:_MEDIA_WORK_WINDOW]
    return wanted_entries, active_entries, extended_top, extended_bottom
