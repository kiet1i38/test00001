"""Connect session-local controllers by their explicit dependency declarations."""

from __future__ import annotations

from dataclasses import fields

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
from m_tui.runtime import RuntimeResources
from m_tui.services.session import SessionController
from m_tui.state.composer import ComposerState
from m_tui.state.conversation import ConversationState
from m_tui.state.downloads import DownloadsState
from m_tui.state.history import HistoryState
from m_tui.state.lifecycle import LifecycleState
from m_tui.state.media import MediaState
from m_tui.state.playback import PlaybackState
from m_tui.state.selection import SelectionState
from m_tui.state.thumbnails import ThumbnailsState
from m_tui.state.viewport import ViewportState
from m_tui.ui.ports import TextualPorts
from m_tui.ui.status import StatusController


class Controllers:
    """Wire required dependencies first, then close peer cycles before mounting."""

    def __init__(
        self,
        *,
        composer_state: ComposerState,
        conversation_state: ConversationState,
        downloads: DownloadsState,
        history_state: HistoryState,
        lifecycle: LifecycleState,
        media_state: MediaState,
        playback_state: PlaybackState,
        resources: RuntimeResources,
        selection_state: SelectionState,
        session: SessionController,
        thumbnails: ThumbnailsState,
        ui: TextualPorts,
        viewport_state: ViewportState,
    ) -> None:
        self.layout = LayoutRenderer()
        self.memory = MemoryController(
            composer_state=composer_state,
            conversation_state=conversation_state,
            history_state=history_state,
            lifecycle=lifecycle,
            resources=resources,
            ui=ui,
        )
        self.history_paint = HistoryPaintController(
            conversation_state=conversation_state,
            history_state=history_state,
            layout=self.layout,
            lifecycle=lifecycle,
            resources=resources,
            ui=ui,
        )
        self.terminal_images = TerminalImagesRenderer(
            lifecycle=lifecycle,
            media_state=media_state,
            playback_state=playback_state,
            resources=resources,
            thumbnails=thumbnails,
            ui=ui,
        )
        self.native_player = NativePlayerController(
            playback_state=playback_state, resources=resources, ui=ui
        )
        self.size_cache = SizeCacheController(
            conversation_state=conversation_state,
            history_paint=self.history_paint,
            lifecycle=lifecycle,
            media_state=media_state,
            resources=resources,
            ui=ui,
        )
        self.invalidation = InvalidationController(
            downloads=downloads,
            media_state=media_state,
            resources=resources,
            size_cache=self.size_cache,
            thumbnails=thumbnails,
            viewport_state=viewport_state,
        )
        self.disk_cache = DiskCacheController(
            conversation_state=conversation_state,
            downloads=downloads,
            media_state=media_state,
            ui=ui,
        )
        self.reply_thumbnails = ReplyThumbnailsController(
            conversation_state=conversation_state,
            disk_cache=self.disk_cache,
            downloads=downloads,
            lifecycle=lifecycle,
            media_state=media_state,
            resources=resources,
            size_cache=self.size_cache,
            thumbnails=thumbnails,
            ui=ui,
        )
        self.cache = CacheController(
            conversation_state=conversation_state,
            media_state=media_state,
            memory=self.memory,
            reply_thumbnails=self.reply_thumbnails,
            terminal_images=self.terminal_images,
            ui=ui,
        )
        self.window_controller = WindowController(
            composer_state=composer_state,
            conversation_state=conversation_state,
            history_state=history_state,
            lifecycle=lifecycle,
            resources=resources,
            ui=ui,
        )
        self.decoder = DecoderController(
            cache=self.cache,
            conversation_state=conversation_state,
            downloads=downloads,
            lifecycle=lifecycle,
            media_state=media_state,
            resources=resources,
            size_cache=self.size_cache,
            ui=ui,
            viewport_state=viewport_state,
        )
        self.clipboard = ClipboardController(
            composer_state=composer_state,
            conversation_state=conversation_state,
            lifecycle=lifecycle,
            resources=resources,
            ui=ui,
        )
        self.history = HistoryController(
            conversation_state=conversation_state,
            history_paint=self.history_paint,
            history_state=history_state,
            layout=self.layout,
            lifecycle=lifecycle,
            resources=resources,
            session=session,
            ui=ui,
            window_controller=self.window_controller,
        )
        self.selection = SelectionController(
            composer_state=composer_state,
            conversation_state=conversation_state,
            history=self.history,
            history_state=history_state,
            layout=self.layout,
            lifecycle=lifecycle,
            resources=resources,
            selection_state=selection_state,
            ui=ui,
        )
        self.scroll = ScrollController(
            conversation_state=conversation_state,
            history=self.history,
            history_state=history_state,
            layout=self.layout,
            lifecycle=lifecycle,
            resources=resources,
            selection=self.selection,
            ui=ui,
            window_controller=self.window_controller,
        )
        self.new_messages = NewMessagesController(
            conversation_state=conversation_state,
            history=self.history,
            history_state=history_state,
            lifecycle=lifecycle,
            scroll=self.scroll,
            selection=self.selection,
            selection_state=selection_state,
            ui=ui,
        )
        self.status = StatusController(
            composer_state=composer_state,
            conversation_state=conversation_state,
            lifecycle=lifecycle,
            new_messages=self.new_messages,
            resources=resources,
            selection=self.selection,
            selection_state=selection_state,
            size_cache=self.size_cache,
            ui=ui,
        )
        self.inbox = InboxController(
            composer_state=composer_state,
            conversation_state=conversation_state,
            lifecycle=lifecycle,
            resources=resources,
            selection=self.selection,
            status=self.status,
            ui=ui,
        )
        self.viewport = ViewportController(
            cache=self.cache,
            conversation_state=conversation_state,
            downloads=downloads,
            history=self.history,
            history_state=history_state,
            layout=self.layout,
            lifecycle=lifecycle,
            media_state=media_state,
            playback_state=playback_state,
            reply_thumbnails=self.reply_thumbnails,
            resources=resources,
            scroll=self.scroll,
            selection=self.selection,
            thumbnails=thumbnails,
            ui=ui,
            viewport_state=viewport_state,
        )
        self.queue = QueueController(
            conversation_state=conversation_state,
            decoder=self.decoder,
            disk_cache=self.disk_cache,
            downloads=downloads,
            lifecycle=lifecycle,
            media_state=media_state,
            resources=resources,
            session=session,
            size_cache=self.size_cache,
            status=self.status,
            thumbnails=thumbnails,
            ui=ui,
            viewport=self.viewport,
            viewport_state=viewport_state,
        )
        self.presentation = PresentationController(
            conversation_state=conversation_state,
            decoder=self.decoder,
            disk_cache=self.disk_cache,
            downloads=downloads,
            lifecycle=lifecycle,
            media_state=media_state,
            queue=self.queue,
            reply_thumbnails=self.reply_thumbnails,
            resources=resources,
            size_cache=self.size_cache,
            ui=ui,
            viewport=self.viewport,
        )
        self.media_layout = LayoutController(
            conversation_state=conversation_state,
            history=self.history,
            history_paint=self.history_paint,
            history_state=history_state,
            layout=self.layout,
            lifecycle=lifecycle,
            presentation=self.presentation,
            resources=resources,
            scroll=self.scroll,
            selection=self.selection,
            size_cache=self.size_cache,
            ui=ui,
            viewport=self.viewport,
            viewport_state=viewport_state,
        )
        self.playback = PlaybackController(
            conversation_state=conversation_state,
            downloads=downloads,
            lifecycle=lifecycle,
            media_layout=self.media_layout,
            media_state=media_state,
            memory=self.memory,
            native_player=self.native_player,
            playback_state=playback_state,
            presentation=self.presentation,
            queue=self.queue,
            resources=resources,
            selection=self.selection,
            selection_state=selection_state,
            size_cache=self.size_cache,
            status=self.status,
            terminal_images=self.terminal_images,
            ui=ui,
            viewport=self.viewport,
            viewport_state=viewport_state,
        )
        self.messages = MessagesRenderer(
            conversation_state=conversation_state,
            history=self.history,
            history_paint=self.history_paint,
            history_state=history_state,
            layout=self.layout,
            lifecycle=lifecycle,
            playback=self.playback,
            presentation=self.presentation,
            reply_thumbnails=self.reply_thumbnails,
            resources=resources,
            scroll=self.scroll,
            selection=self.selection,
            selection_state=selection_state,
            status=self.status,
            ui=ui,
            viewport=self.viewport,
        )
        self.viewer = ViewerController(
            conversation_state=conversation_state,
            downloads=downloads,
            lifecycle=lifecycle,
            media_state=media_state,
            memory=self.memory,
            messages=self.messages,
            native_player=self.native_player,
            playback=self.playback,
            playback_state=playback_state,
            presentation=self.presentation,
            queue=self.queue,
            resources=resources,
            selection=self.selection,
            selection_state=selection_state,
            size_cache=self.size_cache,
            status=self.status,
            ui=ui,
            viewport=self.viewport,
            viewport_state=viewport_state,
        )
        self.conversation = ConversationController(
            composer_state=composer_state,
            conversation_state=conversation_state,
            downloads=downloads,
            history=self.history,
            history_state=history_state,
            inbox=self.inbox,
            invalidation=self.invalidation,
            lifecycle=lifecycle,
            media_state=media_state,
            memory=self.memory,
            messages=self.messages,
            new_messages=self.new_messages,
            playback=self.playback,
            queue=self.queue,
            resources=resources,
            selection=self.selection,
            selection_state=selection_state,
            session=session,
            status=self.status,
            terminal_images=self.terminal_images,
            thumbnails=thumbnails,
            ui=ui,
            viewport=self.viewport,
            window_controller=self.window_controller,
        )
        self.composer = ComposerController(
            submit=lambda: self.send._send_current(_guard_already_set=True),
            composer_state=composer_state,
            conversation=self.conversation,
            conversation_state=conversation_state,
            inbox=self.inbox,
            lifecycle=lifecycle,
            resources=resources,
            status=self.status,
            thumbnails=thumbnails,
            ui=ui,
        )
        self.refresh = RefreshController(
            composer=self.composer,
            composer_state=composer_state,
            conversation=self.conversation,
            conversation_state=conversation_state,
            history_state=history_state,
            inbox=self.inbox,
            lifecycle=lifecycle,
            resources=resources,
            selection_state=selection_state,
            session=session,
            status=self.status,
            ui=ui,
        )
        self.message_actions = MessageActionsController(
            composer=self.composer,
            composer_state=composer_state,
            conversation=self.conversation,
            conversation_state=conversation_state,
            lifecycle=lifecycle,
            messages=self.messages,
            playback=self.playback,
            playback_state=playback_state,
            queue=self.queue,
            refresh=self.refresh,
            resources=resources,
            selection=self.selection,
            selection_state=selection_state,
            session=session,
            status=self.status,
            ui=ui,
            viewport=self.viewport,
        )
        self.navigation = NavigationController(
            clipboard=self.clipboard,
            composer=self.composer,
            composer_state=composer_state,
            conversation=self.conversation,
            conversation_state=conversation_state,
            downloads=downloads,
            history=self.history,
            history_state=history_state,
            inbox=self.inbox,
            lifecycle=lifecycle,
            message_actions=self.message_actions,
            messages=self.messages,
            new_messages=self.new_messages,
            playback=self.playback,
            resources=resources,
            scroll=self.scroll,
            selection=self.selection,
            selection_state=selection_state,
            size_cache=self.size_cache,
            status=self.status,
            ui=ui,
            viewer=self.viewer,
            viewport=self.viewport,
        )
        self.attachments = AttachmentsController(
            upload=lambda thread, path, image: self.send._send_attachment(
                thread, path, image=image
            ),
            composer_state=composer_state,
            conversation=self.conversation,
            conversation_state=conversation_state,
            lifecycle=lifecycle,
            media_state=media_state,
            message_actions=self.message_actions,
            navigation=self.navigation,
            resources=resources,
            scroll=self.scroll,
            selection=self.selection,
            session=session,
            status=self.status,
            ui=ui,
        )
        self.send = SendController(
            attachments=self.attachments,
            composer=self.composer,
            composer_state=composer_state,
            conversation=self.conversation,
            conversation_state=conversation_state,
            lifecycle=lifecycle,
            navigation=self.navigation,
            refresh=self.refresh,
            resources=resources,
            session=session,
            status=self.status,
            ui=ui,
        )

        # Back edges within the same strongly connected component. No UI work runs here.
        self.history_paint.history = self.history
        self.terminal_images.reply_thumbnails = self.reply_thumbnails
        self.native_player.status = self.status
        self.size_cache.history = self.history
        self.size_cache.messages = self.messages
        self.invalidation.playback = self.playback
        self.invalidation.viewer = self.viewer
        self.disk_cache.decoder = self.decoder
        self.disk_cache.presentation = self.presentation
        self.disk_cache.viewport = self.viewport
        self.reply_thumbnails.composer = self.composer
        self.reply_thumbnails.media_layout = self.media_layout
        self.reply_thumbnails.queue = self.queue
        self.cache.presentation = self.presentation
        self.cache.viewport = self.viewport
        self.window_controller.history = self.history
        self.window_controller.messages = self.messages
        self.window_controller.selection = self.selection
        self.decoder.presentation = self.presentation
        self.decoder.status = self.status
        self.decoder.viewport = self.viewport
        self.clipboard.attachments = self.attachments
        self.clipboard.composer = self.composer
        self.clipboard.status = self.status
        self.history.inbox = self.inbox
        self.history.message_actions = self.message_actions
        self.history.messages = self.messages
        self.history.viewport = self.viewport
        self.selection.composer = self.composer
        self.selection.messages = self.messages
        self.selection.scroll = self.scroll
        self.selection.status = self.status
        self.scroll.messages = self.messages
        self.scroll.new_messages = self.new_messages
        self.scroll.viewport = self.viewport
        self.new_messages.messages = self.messages
        self.new_messages.status = self.status
        self.status.composer = self.composer
        self.status.conversation = self.conversation
        self.status.inbox = self.inbox
        self.inbox.composer = self.composer
        self.inbox.conversation = self.conversation
        self.viewport.media_layout = self.media_layout
        self.viewport.playback = self.playback
        self.viewport.presentation = self.presentation
        self.queue.messages = self.messages
        self.queue.presentation = self.presentation
        self.presentation.media_layout = self.media_layout
        self.presentation.messages = self.messages
        self.media_layout.messages = self.messages
        self.playback.message_actions = self.message_actions
        self.playback.messages = self.messages
        self.messages.composer = self.composer
        self.messages.navigation = self.navigation
        self.viewer.message_actions = self.message_actions
        self.conversation.attachments = self.attachments
        self.conversation.composer = self.composer
        self.composer.attachments = self.attachments
        self.refresh.attachments = self.attachments
        self.message_actions.navigation = self.navigation
        self.navigation.attachments = self.attachments

        for controller in vars(self).values():
            for dependency in fields(controller):
                if getattr(controller, dependency.name, None) is None:
                    raise TypeError(
                        f"Missing dependency: {type(controller).__name__}.{dependency.name}"
                    )
