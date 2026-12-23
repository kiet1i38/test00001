"""Offline demo backend with realistic seeded conversations."""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from pathlib import Path

from .models import BackendClosedError, BackendError, Conversation, Message

YOU = "You"

MAX_ATTACHMENT_BYTES = 16 * 1024 * 1024  # 16 MiB per file
MAX_TOTAL_ATTACHMENT_BYTES = 64 * 1024 * 1024  # 64 MiB across all threads

_JPEG_MAGIC = b"\xFF\xD8\xFF"
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


class AttachmentError(BackendError):
    """An attachment operation failed (bad file, unknown id, disk error)."""


def _sniff_image(data: bytes) -> str | None:
    """Return 'jpeg', 'png', or None based on magic bytes."""
    if data.startswith(_JPEG_MAGIC):
        return "jpeg"
    if data.startswith(_PNG_MAGIC):
        return "png"
    return None


@dataclass
class _Thread:
    conversation: Conversation
    messages: list[Message] = field(default_factory=list)
    attachments: dict[str, bytes] = field(default_factory=dict)
    _attachment_counter: int = 0

    def next_attachment_id(self) -> str:
        self._attachment_counter += 1
        return f"att-{self.conversation.id}-{self._attachment_counter}"


def _seed_threads() -> dict[str, _Thread]:
    seeds: list[tuple[Conversation, list[tuple[str, str]]]] = [
        (
            Conversation("alice", "Alice Nguyen", "See you at 5 then!"),
            [
                ("Alice Nguyen", "Hey! Are we still on for today?"),
                (YOU, "Yes — thought we'd grab coffee around 4?"),
                ("Alice Nguyen", "Perfect. That new place on 5th?"),
                (YOU, "Yep, I'll book a table for two."),
                ("Alice Nguyen", "See you at 5 then!"),
            ],
        ),
        (
            Conversation("bob", "Bob Martins", "Shipping Friday, then we celebrate."),
            [
                ("Bob Martins", "Did you see the latest build?"),
                (YOU, "Just pulled it. The new parser is way faster."),
                ("Bob Martins", "Right? Tests are green across the board."),
                (YOU, "Then let's tag the release tomorrow morning."),
                ("Bob Martins", "Shipping Friday, then we celebrate."),
            ],
        ),
        (
            Conversation("family", "Family", "Mom: Dinner at mine on Sunday"),
            [
                ("Mom", "Don't forget dinner at mine on Sunday."),
                ("Dad", "I'll bring the dessert this time."),
                ("Sis", "Can I bring my roommate?"),
                ("Mom", "Of course, the more the merrier."),
                (YOU, "I'll be there around 6."),
                ("Mom", "Dinner at mine on Sunday"),
            ],
        ),
        (
            Conversation("design", "Design crew", "Marta: new mockups are up"),
            [
                ("Marta", "new mockups are up in the shared folder"),
                ("Jonas", "The onboarding flow looks so much cleaner now."),
                (YOU, "Agreed. Left two comments on the settings screen."),
                ("Marta", "Addressed them, take another look when you can."),
            ],
        ),
        (
            Conversation("dave", "Dave K", "thanks for the ride yesterday"),
            [
                ("Dave K", "thanks for the ride yesterday, made my day"),
                (YOU, "Anytime. Same time next week?"),
                ("Dave K", "Works for me. I'll bring coffee."),
            ],
        ),
    ]
    threads: dict[str, _Thread] = {}
    for conversation, messages in seeds:
        threads[conversation.id] = _Thread(
            conversation=conversation,
            messages=[Message(sender=s, text=t) for s, t in messages],
        )
    return threads


class DemoBackend:
    """In-memory backend serving seeded chats; outgoing messages get sender 'You'."""

    def __init__(self) -> None:
        self._threads: dict[str, _Thread] = _seed_threads()
        self._started = False
        self._closed = False
        self._total_attachment_bytes = 0

    def _ensure_running(self) -> None:
        if self._closed or not self._started:
            raise BackendClosedError("demo backend is not running")

    async def start(self) -> None:
        await asyncio.sleep(0)  # yield once, mirroring real backend startup
        self._started = True

    async def conversations(self) -> list[Conversation]:
        self._ensure_running()
        return [thread.conversation for thread in self._threads.values()]

    async def messages(self, thread_id: str) -> list[Message]:
        self._ensure_running()
        thread = self._threads.get(thread_id)
        if thread is None:
            return []
        return list(thread.messages)

    async def send(self, thread_id: str, text: str) -> None:
        self._ensure_running()
        thread = self._threads.get(thread_id)
        if thread is None:
            raise KeyError(f"unknown conversation: {thread_id!r}")
        if not text.strip():
            raise ValueError("cannot send an empty message")
        thread.messages.append(Message(sender=YOU, text=text))
        thread.conversation.preview = text

    async def send_attachment(self, thread_id: str, path: str, *, image: bool) -> None:
        self._ensure_running()
        thread = self._threads.get(thread_id)
        if thread is None:
            raise KeyError(f"unknown conversation: {thread_id!r}")

        file_path = Path(os.path.expanduser(path))
        if not file_path.exists():
            raise AttachmentError(f"file not found: {path}")
        if not file_path.is_file():
            raise AttachmentError(f"not a regular file: {path}")

        size = file_path.stat().st_size
        if size > MAX_ATTACHMENT_BYTES:
            raise AttachmentError(
                f"file is too large: {size} bytes exceeds the "
                f"{MAX_ATTACHMENT_BYTES}-byte limit"
            )
        if self._total_attachment_bytes + size > MAX_TOTAL_ATTACHMENT_BYTES:
            raise AttachmentError(
                f"attachment store is full: {self._total_attachment_bytes} bytes "
                f"used, {size} more would exceed the "
                f"{MAX_TOTAL_ATTACHMENT_BYTES}-byte total limit"
            )

        data = file_path.read_bytes()

        if image:
            kind = _sniff_image(data)
            if kind is None:
                raise AttachmentError(
                    f"not a JPEG or PNG image: {path} "
                    "(only JPEG and PNG images are supported)"
                )
            description = f"Shared an image: {file_path.name}"
        else:
            description = f"Shared a file: {file_path.name}"

        attachment_id = thread.next_attachment_id()
        thread.attachments[attachment_id] = data
        self._total_attachment_bytes += size
        thread.messages.append(
            Message(sender=YOU, text=description, attachment_id=attachment_id)
        )
        thread.conversation.preview = description

    async def download(self, thread_id: str, attachment_id: str, path: str) -> None:
        self._ensure_running()
        thread = self._threads.get(thread_id)
        if thread is None:
            raise KeyError(f"unknown conversation: {thread_id!r}")

        data = thread.attachments.get(attachment_id)
        if data is None:
            raise AttachmentError(
                f"unknown attachment {attachment_id!r} in conversation {thread_id!r}"
            )

        target = Path(os.path.expanduser(path))
        try:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            raise AttachmentError(f"target file already exists: {path}") from None
        except OSError as exc:
            raise AttachmentError(f"cannot create {path}: {exc.strerror or exc}") from exc
        try:
            os.write(fd, data)
        finally:
            os.close(fd)

    async def close(self) -> None:
        self._closed = True
