"""Offline demo backend with realistic seeded conversations."""

from __future__ import annotations

import asyncio
import copy
import io
import os
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from .models import (
    BackendClosedError,
    BackendError,
    Conversation,
    HistoryResult,
    Message,
    Reaction,
    ReplyTo,
    RestoreResult,
    ViewOnceImage,
)
from .view_once import (
    REPLAY_PHOTO_LABEL,
    REPLAY_PHOTO_OPENED_LABEL,
    VIEW_ONCE_PHOTO_LABEL,
    VIEW_ONCE_PHOTO_OPENED_LABEL,
)
from .staging import sniff_view_once_kind_bytes

YOU = "You"

MAX_ATTACHMENT_BYTES = 16 * 1024 * 1024  # 16 MiB per file
MAX_TOTAL_ATTACHMENT_BYTES = 64 * 1024 * 1024  # 64 MiB across all threads

_JPEG_MAGIC = b"\xFF\xD8\xFF"
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _generate_sample_png() -> bytes:
    """Generate a realistic-sized PNG (1200x800) for the demo photo."""
    from PIL import Image as PILImage

    img = PILImage.new("RGB", (1200, 800))
    pixels = img.load()
    for y in range(800):
        for x in range(1200):
            pixels[x, y] = (
                (x * 255) // 1200,
                (y * 255) // 800,
                ((x + y) * 255) // 2000,
            )
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _generate_sample_gif() -> bytes:
    """Generate a small animated GIF for the demo."""
    from PIL import Image as PILImage

    frames = []
    for i in range(4):
        img = PILImage.new("RGB", (64, 48))
        pixels = img.load()
        for y in range(48):
            for x in range(64):
                pixels[x, y] = (
                    ((x + i * 16) * 4) % 256,
                    ((y + i * 8) * 5) % 256,
                    ((x + y + i * 32) * 3) % 256,
                )
        frames.append(img)
    buf = io.BytesIO()
    frames[0].save(
        buf, format="GIF", save_all=True, append_images=frames[1:], duration=200, loop=0
    )
    return buf.getvalue()


def _generate_sample_mp4() -> bytes | None:
    """Generate a short H.264 MP4 with audio via ffmpeg, lazily.

    Returns None when ffmpeg is unavailable.
    """
    import shutil
    import subprocess
    import tempfile

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        return None
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f:
            tmp_path = f.name
        subprocess.run(
            [
                ffmpeg, "-y", "-v", "error",
                "-f", "lavfi", "-i", "testsrc=duration=2:size=640x360:rate=15",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest",
                tmp_path,
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        with open(tmp_path, "rb") as f:
            data = f.read()
        os.unlink(tmp_path)
        return data
    except (OSError, subprocess.SubprocessError):
        return None


_sample_png_cache: bytes | None = None
_sample_gif_cache: bytes | None = None
_sample_mp4_cache: bytes | None = None
_sample_mp4_tried = False


def _get_sample_png() -> bytes:
    global _sample_png_cache
    if _sample_png_cache is None:
        _sample_png_cache = _generate_sample_png()
    return _sample_png_cache


def _get_sample_gif() -> bytes:
    global _sample_gif_cache
    if _sample_gif_cache is None:
        _sample_gif_cache = _generate_sample_gif()
    return _sample_gif_cache


def _get_sample_mp4() -> bytes | None:
    global _sample_mp4_cache, _sample_mp4_tried
    if not _sample_mp4_tried:
        _sample_mp4_tried = True
        _sample_mp4_cache = _generate_sample_mp4()
    return _sample_mp4_cache


class AttachmentError(BackendError):
    """An attachment operation failed (bad file, unknown id, disk error)."""


def _sniff_image(data: bytes) -> str | None:
    """Return 'jpeg', 'png', or None based on magic bytes."""
    if data.startswith(_JPEG_MAGIC):
        return "jpeg"
    if data.startswith(_PNG_MAGIC):
        return "png"
    return None


def _view_once_sent_label(mode: str, kind: str) -> str:
    """Text row shown for a sent view-once item, mirroring the helper."""
    if mode == "replay":
        return "[Replay video sent]" if kind == "video" else "[Replay photo sent]"
    return "[View-once video sent]" if kind == "video" else "[View-once photo sent]"


def _image_dimensions(data: bytes) -> tuple[int, int]:
    """Read demo image dimensions without trusting the input file."""
    try:
        from PIL import Image as PILImage

        with PILImage.open(io.BytesIO(data)) as image:
            width, height = image.size
    except (ImportError, OSError, ValueError):
        return 0, 0
    if not (1 <= width <= 20000 and 1 <= height <= 20000):
        return 0, 0
    return width, height


@dataclass
class _Thread:
    conversation: Conversation
    messages: list[Message] = field(default_factory=list)
    older_pages: list[list[Message]] = field(default_factory=list)
    attachments: dict[str, bytes] = field(default_factory=dict)
    reactions: dict[str, dict[str, str]] = field(default_factory=dict)
    _attachment_counter: int = 0
    _message_counter: int = 0
    history_page: int = 0
    pin_required: bool = False
    # Openings left per view-once message; absent means untouched.
    view_once_openings: dict[str, int] = field(default_factory=dict)

    def next_attachment_id(self) -> str:
        self._attachment_counter += 1
        return f"att-{self.conversation.id}-{self._attachment_counter}"

    def next_message_id(self) -> str:
        self._message_counter += 1
        return f"msg-{self.conversation.id}-{self._message_counter}"


def _seed_threads() -> dict[str, _Thread]:
    seeds: list[tuple[Conversation, list[tuple[str, str]], list[list[tuple[str, str]]]]] = [
        (
            Conversation("alice", "Alice Nguyen", "See you at 5 then!"),
            [
                ("Alice Nguyen", "Hey! Are we still on for today?"),
                (YOU, "Yes — thought we'd grab coffee around 4?"),
                ("Alice Nguyen", "Perfect. That new place on 5th?"),
                (YOU, "Yep, I'll book a table for two."),
                ("Alice Nguyen", "See you at 5 then!"),
            ],
            [
                [
                    ("Alice Nguyen", "Long time no chat! How have you been?"),
                    (YOU, "Been good! Work is keeping me busy."),
                    ("Alice Nguyen", "Same here. We should catch up properly soon."),
                ],
                [
                    ("Alice Nguyen", "Do you remember that trip we planned?"),
                    (YOU, "Of course! We never actually booked it though."),
                    ("Alice Nguyen", "We should fix that this year."),
                    (YOU, "Agreed. Let's pick a weekend next month."),
                ],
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
            [
                [
                    ("Bob Martins", "Hey, got a minute to review my PR?"),
                    (YOU, "Sure, send it over."),
                    ("Bob Martins", "Thanks! It's the refactor we talked about."),
                ],
                [
                    (YOU, "Left some comments on the PR."),
                    ("Bob Martins", "Addressed them all, PTAL."),
                    (YOU, "LGTM. Merging now."),
                ],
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
            [
                [
                    ("Mom", "How was your week?"),
                    (YOU, "Busy but good. How about you?"),
                    ("Dad", "Same old, same old."),
                ],
                [
                    ("Sis", "I found some old photo albums!"),
                    ("Mom", "Bring them on Sunday, we'll look through them."),
                    (YOU, "That sounds fun. I'll bring snacks."),
                ],
            ],
        ),
        (
            Conversation("design", "Design crew", "Marta: new mockups are up", encrypted=True),
            [
                ("Marta", "new mockups are up in the shared folder"),
                ("Jonas", "The onboarding flow looks so much cleaner now."),
                (YOU, "Agreed. Left two comments on the settings screen."),
                ("Marta", "Addressed them, take another look when you can."),
            ],
            [
                [
                    ("Marta", "Welcome to the design crew channel!"),
                    ("Jonas", "Excited to work with everyone here."),
                    (YOU, "Same! Looking forward to it."),
                ],
                [
                    ("Marta", "First project: redesign the settings page."),
                    ("Jonas", "I'll start on the wireframes."),
                    (YOU, "I can help with the content audit."),
                    ("Marta", "Perfect. Let's sync on Thursday."),
                ],
                [
                    ("Jonas", "Wireframes are ready for review."),
                    ("Marta", "Taking a look now."),
                    (YOU, "Left initial thoughts in the doc."),
                ],
            ],
        ),
        (
            Conversation("dave", "Dave K", "thanks for the ride yesterday"),
            [
                ("Dave K", "thanks for the ride yesterday, made my day"),
                (YOU, "Anytime. Same time next week?"),
                ("Dave K", "Works for me. I'll bring coffee."),
            ],
            [],
        ),
        (
            Conversation("empty", "Empty Chat", "No messages yet"),
            [],
            [
                [
                    ("Sam", "Hi! This is the first message in this chat."),
                    (YOU, "Hello! Great to be here."),
                ],
            ],
        ),
        # View-once photos live in their own chat so they never shift the
        # media rows of the design thread, where the demo pictures are.
        (
            Conversation("viewonce", "Nadia", "[View-once photo: open in Messenger]"),
            [
                ("Nadia", "I sent you the studio shots, one is view-once only."),
                (YOU, "Got it, opening it here."),
            ],
            [],
        ),
    ]
    threads: dict[str, _Thread] = {}
    for conversation, messages, older_pages in seeds:
        thread = _Thread(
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
            older_pages=[
                [
                    Message(
                        sender=sender,
                        text=text,
                        id=f"{conversation.id}-old-{page_idx}-{position}",
                        from_me=sender == YOU,
                    )
                    for position, (sender, text) in enumerate(page, start=1)
                ]
                for page_idx, page in enumerate(older_pages, start=1)
            ],
            pin_required=conversation.encrypted,
        )
        threads[conversation.id] = thread

    # Add demo media to the design thread: a realistic photo, a short MP4
    # (when ffmpeg is available), and an animated GIF. Generated lazily so
    # startup stays fast.
    design = threads["design"]

    png_data = _get_sample_png()
    photo_id = design.next_attachment_id()
    design.attachments[photo_id] = png_data
    photo_message_id = design.next_message_id()
    design.messages.append(
        Message(
            sender="Marta",
            text="Shared a photo: mockup.png",
            attachment_id=photo_id,
            id=photo_message_id,
            from_me=False,
            attachment_kind="image",
            attachment_size=len(png_data),
            attachment_width=1200,
            attachment_height=800,
        )
    )
    mp4_data = _get_sample_mp4()
    if mp4_data is not None:
        mp4_id = design.next_attachment_id()
        design.attachments[mp4_id] = mp4_data
        design.messages.append(
            Message(
                sender="Jonas",
                text="Shared a video: demo.mp4",
                attachment_id=mp4_id,
                id=design.next_message_id(),
                from_me=False,
                attachment_kind="video",
                attachment_size=len(mp4_data),
                attachment_width=640,
                attachment_height=360,
            )
        )

    gif_data = _get_sample_gif()
    gif_id = design.next_attachment_id()
    design.attachments[gif_id] = gif_data
    design.messages.append(
        Message(
            sender="Jonas",
            text="Shared an animation: flow.gif",
            attachment_id=gif_id,
            id=design.next_message_id(),
            from_me=False,
            attachment_kind="video",
            attachment_size=len(gif_data),
            attachment_width=64,
            attachment_height=48,
        )
    )
    design.conversation.preview = "Shared an animation: flow.gif"

    # Two view-once photos: one single opening and one that allows a replay.
    # The picture never has an attachment id, so it can only leave the helper
    # through open_view_once.
    viewonce = threads["viewonce"]
    viewonce.messages.append(
        Message(
            sender="Nadia",
            text=VIEW_ONCE_PHOTO_LABEL,
            id=viewonce.next_message_id(),
            from_me=False,
            view_once="available",
        )
    )
    viewonce.messages.append(
        Message(
            sender="Nadia",
            text=REPLAY_PHOTO_LABEL,
            id=viewonce.next_message_id(),
            from_me=False,
            view_once="available",
        )
    )
    viewonce.conversation.preview = REPLAY_PHOTO_LABEL

    # Reply-thumbnail demo: photo + reply at the start of the dave thread,
    # so design-thread rows never push the photo out of the prefetch range.
    dave = threads["dave"]
    dave_png_data = _get_sample_png()
    dave_photo_att_id = dave.next_attachment_id()
    dave.attachments[dave_photo_att_id] = dave_png_data
    dave_photo_msg_id = dave.next_message_id()
    dave_photo = Message(
        sender="Dave K",
        text="Shared a photo: ride.png",
        attachment_id=dave_photo_att_id,
        id=dave_photo_msg_id,
        from_me=False,
        attachment_kind="image",
        attachment_size=len(dave_png_data),
        attachment_width=1200,
        attachment_height=800,
    )
    dave_reply = Message(
        sender=YOU,
        text="Great shot! Same route next week?",
        id=dave.next_message_id(),
        from_me=True,
        reply_to=ReplyTo(
            sender="Dave K",
            text="Shared a photo: ride.png",
            id=dave_photo_msg_id,
        ),
    )
    dave.messages.insert(0, dave_reply)
    dave.messages.insert(0, dave_photo)
    return threads


class DemoBackend:
    """In-memory backend serving seeded chats; outgoing messages get sender 'You'."""

    DEMO_PIN = "123456"
    MAX_PIN_ATTEMPTS = 3

    def __init__(self) -> None:
        self._threads: dict[str, _Thread] = _seed_threads()
        self._started = False
        self._closed = False
        self._total_attachment_bytes = 0
        self._restore_attempts = 0
        self._history_pin_verified = False
        self.view_once_sent: list[tuple[str, str, str]] = []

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
                reply_to=ReplyTo(sender=target.sender, text=preview[:120], id=target.id),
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
        target.attachment_kind = ""
        target.attachment_size = 0
        target.attachment_width = 0
        target.attachment_height = 0
        target.text = ""
        target.reply_to = None
        target.reactions = []
        target.unsent = True
        thread.reactions.pop(target.id, None)
        if thread.messages and thread.messages[-1] is target:
            thread.conversation.preview = "Message unsent"

    async def open_view_once(self, thread_id: str, message_id: str) -> ViewOnceImage:
        self._ensure_running()
        thread = self._thread(thread_id)
        target = self._action_target(thread, message_id)
        if target.view_once == "opened":
            raise BackendError("Already opened.")
        replay = target.text == REPLAY_PHOTO_LABEL
        if target.view_once != "available" or not (
            replay or target.text == VIEW_ONCE_PHOTO_LABEL
        ):
            raise BackendError(
                "This photo can no longer be opened here. Open it in Messenger."
            )
        # A replay photo may be opened twice; a plain one only once.
        default_left = 2 if replay else 1
        left = thread.view_once_openings.get(target.id, default_left) - 1
        thread.view_once_openings[target.id] = left
        if left <= 0:
            target.view_once = "opened"
            target.text = (
                REPLAY_PHOTO_OPENED_LABEL if replay else VIEW_ONCE_PHOTO_OPENED_LABEL
            )
            if thread.messages and thread.messages[-1] is target:
                thread.conversation.preview = target.text
        return ViewOnceImage(
            image=_get_sample_png(), mime="image/png", replays_left=max(0, left)
        )

    async def send_attachment(
        self, thread_id: str, path: str, *, image: bool, view_once: str = ""
    ) -> None:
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

        if view_once:
            if view_once not in ("once", "replay"):
                raise AttachmentError(
                    f"invalid view-once mode {view_once!r}; expected once or replay"
                )
            kind = sniff_view_once_kind_bytes(data[:512])
            if not kind:
                raise AttachmentError(
                    "view once works for JPEG, PNG, WebP and MP4 files only"
                )
            if not thread.conversation.encrypted:
                raise AttachmentError("view once works only in encrypted chats")
            label = _view_once_sent_label(view_once, kind)
            thread.messages.append(
                Message(
                    sender=YOU,
                    text=label,
                    id=thread.next_message_id(),
                    from_me=True,
                )
            )
            thread.conversation.preview = label
            self.view_once_sent.append((thread_id, view_once, kind))
            return

        if image:
            kind = _sniff_image(data)
            if kind is None:
                raise AttachmentError(
                    f"not a JPEG or PNG image: {path} "
                    "(only JPEG and PNG images are supported)"
                )
            description = f"Shared an image: {file_path.name}"
            attachment_kind = "image"
        else:
            description = f"Shared a file: {file_path.name}"
            attachment_kind = "file"

        attachment_width, attachment_height = _image_dimensions(data) if image else (0, 0)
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
                attachment_kind=attachment_kind,
                attachment_size=size,
                attachment_width=attachment_width,
                attachment_height=attachment_height,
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
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        except FileExistsError:
            raise AttachmentError(f"target file already exists: {path}") from None
        except OSError as exc:
            raise AttachmentError(f"cannot create {path}: {exc.strerror or exc}") from exc
        try:
            if os.name == "nt":
                from .privacy import restrict_windows_access

                restrict_windows_access(target)
            os.write(fd, data)
        finally:
            os.close(fd)

    async def load_history(self, thread_id: str) -> HistoryResult:
        self._ensure_running()
        thread = self._threads.get(thread_id)
        if thread is None:
            raise KeyError(f"unknown conversation: {thread_id!r}")
        if thread.pin_required and not self._history_pin_verified:
            return HistoryResult(status="pin_required")
        if thread.history_page >= len(thread.older_pages):
            return HistoryResult(status="end")
        page = thread.older_pages[thread.history_page]
        thread.history_page += 1
        thread.messages = list(page) + thread.messages
        return HistoryResult(status="loaded", added=len(page))

    async def restore_history(self, pin: str | None = None) -> RestoreResult:
        self._ensure_running()
        if pin is None:
            # Resume a pending setup; the demo has nothing pending.
            return RestoreResult(status="done")
        if pin != self.DEMO_PIN:
            self._restore_attempts += 1
            remaining = max(0, self.MAX_PIN_ATTEMPTS - self._restore_attempts)
            if remaining == 0:
                return RestoreResult(status="locked", attempts_remaining=0)
            return RestoreResult(status="wrong_pin", attempts_remaining=remaining)
        self._history_pin_verified = True
        return RestoreResult(status="done")

    async def close(self) -> None:
        self._closed = True
