from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .session import SessionController


def _download_path_taken(error: Exception, path: Path) -> bool:
    if isinstance(error, FileExistsError):
        return True
    reason = str(error).casefold()
    return os.path.lexists(path) and ("exist" in reason or "eexist" in reason)


@dataclass(frozen=True, slots=True)
class DownloadResult:
    error: Exception | None = None
    cancelled: bool = False


async def download(
    session: SessionController,
    thread_id: str,
    attachment_id: str,
    path: str,
    current: Callable[[], bool],
) -> DownloadResult:
    try:
        async with session.lock:
            if not current():
                return DownloadResult(cancelled=True)
            await session._ensure_started_locked()
            if not current():
                return DownloadResult(cancelled=True)
            await session.backend.download(thread_id, attachment_id, path)
    except Exception as exc:
        return DownloadResult(error=exc)
    return DownloadResult()
