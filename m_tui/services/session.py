"""A single backend start and lock shared by all operations."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from m_tui.models import Backend
from m_tui.state.lifecycle import LifecycleState


@dataclass
class SessionController:
    backend: Backend
    lock: asyncio.Lock
    lifecycle: LifecycleState

    async def _ensure_started_locked(self) -> None:
        if not self.lifecycle.started:
            await self.backend.start()
            self.lifecycle.started = True
