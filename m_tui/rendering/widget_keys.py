from __future__ import annotations

from m_tui.models import Message


def compute_widget_keys(
    messages: list[Message],
) -> list[tuple[Message, tuple[str, str, int], int, int]]:
    """compute (message, widget_key, album_index, album_size) for each.

    Messages sharing the same id form an album; each attachment gets its
    own widget keyed by (id, attachment_id, occurrence).
    """
    result: list[tuple[Message, tuple[str, str, int], int, int]] = []
    # Group by message id to compute album sizes.
    id_counts: dict[str, int] = {}
    for m in messages:
        mid = str(m.id)
        id_counts[mid] = id_counts.get(mid, 0) + 1
    id_seen: dict[str, int] = {}
    att_seen: dict[tuple[str, str], int] = {}
    for m in messages:
        mid = str(m.id)
        aid = str(m.attachment_id)
        idx = id_seen.get(mid, 0)
        id_seen[mid] = idx + 1
        occ_key = (mid, aid)
        occ = att_seen.get(occ_key, 0)
        att_seen[occ_key] = occ + 1
        album_size = id_counts[mid]
        widget_key = (mid, aid, occ)
        result.append((m, widget_key, idx, album_size))
    return result
