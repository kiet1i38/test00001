"""Connect session-local controllers by their explicit dependency declarations."""

from __future__ import annotations

from m_tui.controllers.attachments import AttachmentsController
from m_tui.controllers.clipboard import ClipboardController
from m_tui.controllers.composer import ComposerController
from m_tui.controllers.conversation import ConversationController
from m_tui.controllers.history import HistoryController
from m_tui.controllers.history_paint import HistoryPaintController
from m_tui.controllers.inbox import InboxController
from m_tui.controllers.memory import MemoryController
from m_tui.controllers.message_actions import MessageActionsController
from m_tui.controllers.navigation import NavigationController
from m_tui.controllers.new_messages import NewMessagesController
from m_tui.controllers.playback import PlaybackController
from m_tui.controllers.refresh import RefreshController
from m_tui.controllers.scroll import ScrollController
from m_tui.controllers.selection import SelectionController
from m_tui.controllers.send import SendController
from m_tui.controllers.viewer import ViewerController
from m_tui.controllers.window_controller import WindowController
from m_tui.media_runtime.cache import CacheController
from m_tui.media_runtime.decoder import DecoderController
from m_tui.media_runtime.disk_cache import DiskCacheController
from m_tui.media_runtime.invalidation import InvalidationController
from m_tui.media_runtime.layout import LayoutController
from m_tui.media_runtime.native_player import NativePlayerController
from m_tui.media_runtime.presentation import PresentationController
from m_tui.media_runtime.queue import QueueController
from m_tui.media_runtime.reply_thumbnails import ReplyThumbnailsController
from m_tui.media_runtime.size_cache import SizeCacheController
from m_tui.media_runtime.viewport import ViewportController
from m_tui.rendering.layout import LayoutRenderer
from m_tui.rendering.messages import MessagesRenderer
from m_tui.rendering.terminal_runtime import TerminalImagesRenderer
from m_tui.ui.status import StatusController


class Controllers:
    """The composition root. Controllers receive only their declared peers."""

    def __init__(self, **dependencies):
        self.attachments = AttachmentsController()
        self.clipboard = ClipboardController()
        self.composer = ComposerController()
        self.conversation = ConversationController()
        self.history = HistoryController()
        self.history_paint = HistoryPaintController()
        self.inbox = InboxController()
        self.memory = MemoryController()
        self.message_actions = MessageActionsController()
        self.navigation = NavigationController()
        self.new_messages = NewMessagesController()
        self.playback = PlaybackController()
        self.refresh = RefreshController()
        self.scroll = ScrollController()
        self.selection = SelectionController()
        self.send = SendController()
        self.viewer = ViewerController()
        self.window_controller = WindowController()
        self.cache = CacheController()
        self.decoder = DecoderController()
        self.disk_cache = DiskCacheController()
        self.invalidation = InvalidationController()
        self.media_layout = LayoutController()
        self.native_player = NativePlayerController()
        self.presentation = PresentationController()
        self.queue = QueueController()
        self.reply_thumbnails = ReplyThumbnailsController()
        self.size_cache = SizeCacheController()
        self.viewport = ViewportController()
        self.layout = LayoutRenderer()
        self.messages = MessagesRenderer()
        self.terminal_images = TerminalImagesRenderer()
        self.status = StatusController()
        available = {**dependencies, **vars(self)}
        for controller in vars(self).values():
            for name in type(controller).__annotations__:
                setattr(controller, name, available[name])
