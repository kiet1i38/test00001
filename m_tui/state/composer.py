from __future__ import annotations

from dataclasses import dataclass, field

from m_tui.models import ReplyTo

ReplyTarget = tuple[str, str, ReplyTo]


@dataclass(frozen=True, slots=True)
class Submission:
    thread_id: str
    text: str
    reply: ReplyTarget | None
    revision: int
    open_token: int
    generation: int
    transfer: int | None


@dataclass(slots=True)
class ComposerState:
    reply_target: tuple[str, str, ReplyTo] | None = None
    drafts: dict[str, str] = field(default_factory=dict)
    draft_cursors: dict[str, int] = field(default_factory=dict)
    reply_drafts: dict[str, tuple[str, str, ReplyTo]] = field(default_factory=dict)
    restoring: bool = False
    revisions: dict[str, int] = field(default_factory=dict)
    meta_ai_hint_state: str = ""
    send_generation: int = 0
    transfer_generation: int = 0
    sending: bool = False
    send_submission_active: bool = False
    send_submission_finished_at: float = 0.0
    transferring: bool = False
    clipboard_reading: bool = False
    clipboard_generation: int = 0
    last_paste_handled_at: float = 0.0
    win_ctrl_v_down: bool = False
    reply_click_chain: bool = False

    def save(self, thread: str, text: str, cursor: int, reply: ReplyTarget | None) -> None:
        if reply and reply[0] != thread:
            reply = None
        if self.drafts.get(thread, "") != text or self.reply_drafts.get(thread) != reply:
            self.revisions[thread] = self.revisions.get(thread, 0) + 1
        if text:
            self.drafts[thread] = text
            self.draft_cursors[thread] = cursor
        else:
            self.drafts.pop(thread, None)
            self.draft_cursors.pop(thread, None)
        if reply:
            self.reply_drafts[thread] = reply
        else:
            self.reply_drafts.pop(thread, None)

    def begin_send(self, thread: str, token: int, *, staged: bool) -> Submission:
        self.send_generation += 1
        self.sending = True
        if staged:
            self.transfer_generation += 1
            self.transferring = True
        return Submission(
            thread,
            self.drafts.get(thread, ""),
            self.reply_drafts.get(thread),
            self.revisions.get(thread, 0),
            token,
            self.send_generation,
            self.transfer_generation if staged else None,
        )

    def acknowledge(self, sent: Submission) -> bool:
        thread = sent.thread_id
        if (
            self.send_generation != sent.generation
            or self.revisions.get(thread, 0) != sent.revision
            or self.drafts.get(thread, "") != sent.text
            or self.reply_drafts.get(thread) != sent.reply
        ):
            return False
        self.save(thread, "", 0, None)
        return True
