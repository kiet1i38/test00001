"""Shared data model and backend interface for m-tui."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass(slots=True)
class Conversation:
    """A single chat thread as shown in the conversation list."""

    id: str
    title: str
    preview: str
    encrypted: bool = False


@dataclass(frozen=True, slots=True)
class ReplyTo:
    """A bounded preview of the message quoted by a reply."""

    sender: str
    text: str
    id: str = ""


@dataclass(frozen=True, slots=True)
class Reaction:
    """An aggregated emoji reaction on a message."""

    emoji: str
    count: int
    mine: bool = False


@dataclass(slots=True)
class Message:
    """A single message inside a conversation."""

    sender: str
    text: str
    attachment_id: str = ""
    id: str = ""
    from_me: bool = False
    reply_to: ReplyTo | None = None
    reactions: list[Reaction] = field(default_factory=list)
    unsent: bool = False
    attachment_kind: str = ""
    attachment_size: int = 0
    timestamp_ms: int = 0
    attachment_width: int = 0
    attachment_height: int = 0
    view_once: str = ""  # "" | "available" | "opened"


@dataclass(slots=True)
class HistoryResult:
    """Result of a load_history request."""

    status: str  # "loaded" | "end" | "pin_required" | "restore_pending" | "unavailable"
    added: int = 0
    reason: str = ""


@dataclass(slots=True)
class RestoreResult:
    """Result of a restore_history request."""

    status: str  # "done" | "already_done" | "wrong_pin" | "locked" | "invalid_pin" | "unavailable"
    attempts_remaining: int | None = None
    reason: str = ""


@dataclass(slots=True)
class ViewOnceImage:
    """One opened view-once picture.

    The picture bytes are held only for the decode that follows and are
    excluded from ``repr`` so they can never reach logs, tracebacks or
    debug output.
    """

    image: bytes = field(repr=False)
    mime: str = ""
    replays_left: int = 0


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

    async def reply(self, thread_id: str, message_id: str, text: str) -> None:
        """Reply to a confirmed message in the same conversation."""
        ...

    async def react(self, thread_id: str, message_id: str, emoji: str) -> None:
        """Add, change, or remove (with an empty emoji) my reaction."""
        ...

    async def unsend(self, thread_id: str, message_id: str) -> None:
        """Unsend one of my confirmed messages for everyone."""
        ...

    async def open_view_once(self, thread_id: str, message_id: str) -> ViewOnceImage:
        """Open a received view-once photo once, telling its sender.

        The helper sends the "opened" notice before it returns the picture,
        so a failure may already have counted as an opening; the call is
        never retried automatically.
        """
        ...

    async def send_attachment(
        self, thread_id: str, path: str, *, image: bool, view_once: str = ""
    ) -> None:
        """Send a local file as an attachment to a conversation.

        ``view_once`` is "", "once", or "replay"; empty means an ordinary
        attachment.
        """
        ...

    async def download(self, thread_id: str, attachment_id: str, path: str) -> None:
        """Download an attachment from a conversation to a local file."""
        ...

    async def load_history(self, thread_id: str) -> HistoryResult:
        """Load one page of older messages for a conversation."""
        ...

    async def restore_history(self, pin: str | None = None) -> RestoreResult:
        """Restore encrypted history enrollment, optionally with a PIN."""
        ...

    async def close(self) -> None:
        """Release all resources. Must be idempotent."""
        ...
