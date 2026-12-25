from __future__ import annotations

from dataclasses import dataclass, field

from m_tui.models import ReplyTo


@dataclass(slots=True)
class ComposerState:
    reply_target: tuple[str, str, ReplyTo] | None = None
    drafts: dict[str, str] = field(default_factory=dict)
    draft_cursors: dict[str, int] = field(default_factory=dict)
    reply_drafts: dict[str, tuple[str, str, ReplyTo]] = field(default_factory=dict)
    pending_composer_values: list[str] = field(default_factory=list)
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
