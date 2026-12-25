"""One delivery attempt. The controller owns sequencing and draft changes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from m_tui.models import Backend
from m_tui.staging import is_unconfirmed_send_error

from .session import SessionController

if TYPE_CHECKING:
    from m_tui.staging import StagedAttachment


@dataclass(frozen=True, slots=True)
class Delivery:
    error: Exception | None = None
    unconfirmed: bool = False
    cancelled: bool = False


async def deliver(
    session: SessionController,
    current: Callable[[], bool],
    attempt: Callable[[Backend], Awaitable[object]],
) -> Delivery:
    """Check ownership after waiting for both the shared lock and start."""
    try:
        async with session.lock:
            if not current():
                return Delivery(cancelled=True)
            await session._ensure_started_locked()
            if not current():
                return Delivery(cancelled=True)
            await attempt(session.backend)
    except Exception as exc:
        return Delivery(error=exc, unconfirmed=is_unconfirmed_send_error(exc))
    return Delivery()


async def send_text(backend: Backend, thread_id: str, text: str, reply_id: str | None):
    if reply_id is None:
        return await backend.send(thread_id, text)
    return await backend.reply(thread_id, reply_id, text)


async def send_staged(backend: Backend, thread_id: str, item: StagedAttachment):
    if item.view_once:
        return await backend.send_attachment(
            thread_id,
            str(item.path),
            image=item.view_once_kind == "photo",
            view_once=item.view_once,
        )
    return await backend.send_attachment(thread_id, str(item.path), image=item.send_as_image)
