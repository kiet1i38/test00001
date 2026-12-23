"""Offline demo backend with realistic seeded conversations."""

from __future__ import annotations

import asyncio
import copy
import os
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from .models import BackendClosedError, BackendError, Conversation, Message, Reaction, ReplyTo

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
    reactions: dict[str, dict[str, str]] = field(default_factory=dict)
    _attachment_counter: int = 0
    _message_counter: int = 0

    def next_attachment_id(self) -> str:
        self._attachment_counter += 1
        return f"att-{self.conversation.id}-{self._attachment_counter}"

    def next_message_id(self) -> str:
        self._message_counter += 1
        return f"msg-{self.conversation.id}-{self._message_counter}"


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
            messages=[
                Message(
                    sender=sender,
                    text=text,
                    id=f"{conversation.id}-seed-{position}",
                    from_me=sender == YOU,
                )
                for position, (sender, text) in enumerate(messages, start=1)
            ],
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

    def _thread(self, thread_id: str) -> _Thread:
        thread = self._threads.get(thread_id)
        if thread is None:
            raise KeyError(f"unknown conversation: {thread_id!r}")
        return thread

    @staticmethod
    def _action_target(thread: _Thread, message_id: str) -> Message:
        for message in thread.messages:
            if message.id == message_id:
                if message.unsent:
                    raise BackendError("message is unsent and not actionable")
                return message
        raise BackendError("unknown message in this conversation")

    @staticmethod
    def _sync_reactions(thread: _Thread, message: Message) -> None:
        aggregated: dict[str, Reaction] = {}
        for sender, emoji in thread.reactions.get(message.id, {}).items():
            if not emoji:
                continue
            current = aggregated.get(emoji)
            aggregated[emoji] = Reaction(
                emoji=emoji,
                count=(current.count if current else 0) + 1,
                mine=(current.mine if current else False) or sender == YOU,
            )
        message.reactions = [aggregated[emoji] for emoji in sorted(aggregated)]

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
        return copy.deepcopy(thread.messages)

    async def send(self, thread_id: str, text: str) -> None:
        self._ensure_running()
        thread = self._thread(thread_id)
        if not text.strip():
            raise ValueError("cannot send an empty message")
        thread.messages.append(
            Message(
                sender=YOU,
                text=text,
                id=thread.next_message_id(),
                from_me=True,
            )
        )
        thread.conversation.preview = text

    async def reply(self, thread_id: str, message_id: str, text: str) -> None:
        self._ensure_running()
        thread = self._thread(thread_id)
        target = self._action_target(thread, message_id)
        if not text.strip():
            raise ValueError("cannot send an empty reply")
        preview = target.text
        if not preview:
            preview = "Shared an attachment" if target.attachment_id else "Unavailable message"
        thread.messages.append(
            Message(
                sender=YOU,
                text=text,
                id=thread.next_message_id(),
                from_me=True,
                reply_to=ReplyTo(sender=target.sender, text=preview[:120]),
            )
        )
        thread.conversation.preview = text

    async def react(self, thread_id: str, message_id: str, emoji: str) -> None:
        self._ensure_running()
        thread = self._thread(thread_id)
        target = self._action_target(thread, message_id)
        if len(emoji.encode("utf-8")) > 64 or any(
            unicodedata.category(character) == "Cc" for character in emoji
        ):
            raise ValueError("invalid reaction emoji")
        reactions = thread.reactions.setdefault(target.id, {})
        if emoji:
            reactions[YOU] = emoji
        else:
            reactions.pop(YOU, None)
        if not reactions:
            thread.reactions.pop(target.id, None)
        self._sync_reactions(thread, target)

    async def unsend(self, thread_id: str, message_id: str) -> None:
        self._ensure_running()
        thread = self._thread(thread_id)
        target = self._action_target(thread, message_id)
        if not target.from_me and target.sender != YOU:
            raise BackendError("only your own messages can be unsent")
        if target.attachment_id:
            data = thread.attachments.pop(target.attachment_id, None)
            if data is not None:
                self._total_attachment_bytes = max(
                    0, self._total_attachment_bytes - len(data)
                )
        target.attachment_id = ""
        target.text = ""
        target.reply_to = None
        target.reactions = []
        target.unsent = True
        thread.reactions.pop(target.id, None)
        if thread.messages and thread.messages[-1] is target:
            thread.conversation.preview = "Message unsent"

    async def send_attachment(self, thread_id: str, path: str, *, image: bool) -> None:
        self._ensure_running()
        thread = self._thread(thread_id)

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
            Message(
                sender=YOU,
                text=description,
                attachment_id=attachment_id,
                id=thread.next_message_id(),
                from_me=True,
            )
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
