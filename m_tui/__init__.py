"""m-tui: a terminal messenger client with pluggable backends."""

from .models import Conversation, Message

__version__ = "0.1.0"

__all__ = ["Conversation", "Message", "__version__"]
