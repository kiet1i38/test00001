"""Identify explicit removals without evicting messages outside a window."""

from collections.abc import Iterator

from m_tui.models import Message


def removed_attachments(previous: list[Message], current: list[Message]) -> Iterator[Message]:
    by_part = {(m.id, m.attachment_id): m for m in current}
    for old in previous:
        if not old.id or not old.attachment_id:
            continue
        match = by_part.get((old.id, old.attachment_id)) or by_part.get((old.id, ""))
        if match is not None and (match.unsent or not match.attachment_id):
            yield old
