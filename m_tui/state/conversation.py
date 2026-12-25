from __future__ import annotations

from dataclasses import dataclass, field

from m_tui.models import Conversation, Message


@dataclass(slots=True)
class ConversationState:
    conversations: list[Conversation] = field(default_factory=list)
    visible_conversations: list[Conversation] = field(default_factory=list)
    selected_id: str | None = None
    highlighted_id: str | None = None
    rendered_thread_id: str | None = None
    current_messages: list[Message] = field(default_factory=list)
    new_message_ids: dict[str, list[str]] = field(default_factory=dict)
    conversation_generation: int = 0
    open_token: int = 0
    message_generation: int = 0
    loading_messages: bool = False
