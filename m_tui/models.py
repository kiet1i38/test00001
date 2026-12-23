"""Shared data model and backend interface for m-tui."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass
class Conversation:
    """A single chat thread as shown in the conversation list."""

    id: str
    title: str
    preview: str
    encrypted: bool = False


@dataclass
class Message:
    """A single message inside a conversation."""

    sender: str
    text: str
    attachment_id: str = ""


class BackendError(Exception):
    """Base class for backend failures with messages safe to show the user."""


class BackendUnavailableError(BackendError):
    """The backend could not be set up (e.g. the native binary is missing)."""


class BackendClosedError(BackendError):
    """An operation was attempted on a backend that is not running."""


class Backend(Protocol):
    """Interface implemented by every m-tui backend."""

    async def start(self) -> None:
        """Prepare the backend for use (spawn processes, load data, ...)."""
        ...

    async def conversations(self) -> list[Conversation]:
        """Return the list of conversations, most recent first."""
        ...

    async def messages(self, thread_id: str) -> list[Message]:
        """Return the messages of one conversation, oldest first."""
        ...

    async def send(self, thread_id: str, text: str) -> None:
        """Send an outgoing message (sender 'You') to a conversation."""
        ...

    async def send_attachment(self, thread_id: str, path: str, *, image: bool) -> None:
        """Send a local file as an attachment to a conversation."""
        ...

    async def download(self, thread_id: str, attachment_id: str, path: str) -> None:
        """Download an attachment from a conversation to a local file."""
        ...

    async def close(self) -> None:
        """Release all resources. Must be idempotent."""
        ...
