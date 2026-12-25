"""Read-only RPCs. Callers decide whether a snapshot is still current."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Awaitable, Generic, TypeVar

from m_tui.models import Conversation, Message

from .session import SessionController

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class Snapshot(Generic[T]):
    items: list[T] | None = None
    error: Exception | None = None


async def read_snapshot(
    session: SessionController, current: Callable[[], bool], fetch: Callable[[], Awaitable[list[T]]]
) -> Snapshot[T]:
    try:
        async with session.lock:
            if not current():
                return Snapshot()
            await session._ensure_started_locked()
            if not current():
                return Snapshot()
            return Snapshot(items=await fetch())
    except Exception as exc:
        return Snapshot(error=exc)


async def conversations(
    session: SessionController, current: Callable[[], bool]
) -> Snapshot[Conversation]:
    return await read_snapshot(session, current, session.backend.conversations)


async def messages(
    session: SessionController, current: Callable[[], bool], thread_id: str, refresh: bool
) -> Snapshot[Message]:
    def fetch():
        if refresh and getattr(session.backend, "supports_refresh", False):
            return session.backend.messages(thread_id, refresh=True)
        return session.backend.messages(thread_id)

    return await read_snapshot(session, current, fetch)
