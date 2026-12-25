from __future__ import annotations

from textual import events
from textual.containers import VerticalScroll
from textual.geometry import Size


class ConversationView(VerticalScroll):
    """A focusable, scrollable message list with ID-based selection."""

    can_focus = True
    _clear_selection_after_scroll = False

    def _scroll_to(
        self,
        x: float | None = None,
        y: float | None = None,
        **kwargs,
    ) -> bool:
        """Check selection after a user scroll, including animated scrolls."""
        check_selection = self._clear_selection_after_scroll
        self._clear_selection_after_scroll = False
        anchor = None
        if check_selection:
            capture = getattr(self.app, "_capture_selection_scroll_anchor", None)
            if capture is not None:
                anchor = capture()
        if anchor is not None:
            previous = kwargs.get("on_complete")

            def completed():
                try:
                    if previous is not None:
                        return previous()
                finally:
                    handler = getattr(self.app, "_clear_selection_after_user_scroll", None)
                    if handler is not None:
                        handler(anchor)

            kwargs["on_complete"] = completed
        return super()._scroll_to(x, y, **kwargs)

    @property
    def is_pinned(self) -> bool:
        """True while the view follows the newest message."""
        return self.is_anchored and not self._anchor_released

    async def _on_key(self, event: events.Key) -> None:
        handler = getattr(self.app, "_handle_message_log_key", None)
        if handler is not None:
            await handler(event)

    async def _on_click(self, event: events.Click) -> None:
        if event.widget is self:
            self.focus()

    def _on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        """Wheel up: mark user scroll intent and check near-top history load.

        Plain (non-async) method: Textual dispatches the handler of every
        class in the MRO, so the base scroll behavior still runs.  Calling
        super() here would scroll twice.  The history hold is NOT released
        here; _on_conversation_scroll moves it by the scroll delta instead.
        """
        app = self.app
        sixel_hook = getattr(app, "_enter_sixel_fast_scroll", None)
        if sixel_hook is not None:
            sixel_hook()
        # Check BEFORE marking intent: the retry gap is measured from the
        # previous input event, not this one.
        checker = getattr(app, "_maybe_load_history_near_top", None)
        if checker is not None:
            checker()
        marker = getattr(app, "_mark_user_scroll_intent", None)
        if marker is not None:
            marker()

    def _on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        """Wheel down: mark user scroll intent."""
        sixel_hook = getattr(self.app, "_enter_sixel_fast_scroll", None)
        if sixel_hook is not None:
            sixel_hook()
        marker = getattr(self.app, "_mark_user_scroll_intent", None)
        if marker is not None:
            marker()

    def _on_scroll_to(self, message) -> None:
        """Scrollbar drag: mark user intent.  Base Widget handler scrolls."""
        marker = getattr(self.app, "_mark_user_scroll_intent", None)
        if marker is not None:
            marker()

    def _on_scroll_up(self, message) -> None:
        """Scrollbar up button: mark user intent.  Base handler scrolls."""
        marker = getattr(self.app, "_mark_user_scroll_intent", None)
        if marker is not None:
            marker()

    def _on_scroll_down(self, message) -> None:
        """Scrollbar down button: mark user intent.  Base handler scrolls."""
        marker = getattr(self.app, "_mark_user_scroll_intent", None)
        if marker is not None:
            marker()

    def _size_updated(
        self,
        size: Size,
        virtual_size: Size,
        container_size: Size,
        layout: bool = True,
    ) -> bool:
        """Re-apply the history hold when virtual_size changes.

        Photos loading above the viewport grow virtual_size without going
        through _render_messages.  The apply runs synchronously after
        super(): virtual_size and widget virtual_region are current here.
        """
        if (
            size == self._size
            and virtual_size == self.virtual_size
            and container_size == self._container_size
        ):
            return False
        changed = super()._size_updated(size, virtual_size, container_size, layout)
        if changed:
            handler = getattr(self.app, "_on_history_layout_changed", None)
            if handler is not None:
                handler()
        return changed

    def watch_virtual_size(self, old_value: Size, new_value: Size) -> None:
        """Synchronously shift scroll_y when content above the viewport grows.

        Fires when virtual_size is set during layout, before the compositor
        update and paint.  When a history hold is active, growth from
        prepended messages or photos loading above shifts everything down;
        adjusting scroll_y here keeps the held widget at the same screen row
        in the same paint cycle, without waiting for a deferred callback.
        The deferred _apply_history_hold still runs afterwards to fine-tune
        using exact widget positions.
        """
        delta = new_value.height - old_value.height
        if delta == 0:
            return
        handler = getattr(self.app, "_on_history_virtual_size_changed", None)
        if handler is not None:
            handler(delta)

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        if round(old_value) == round(new_value):
            return
        handler = getattr(self.app, "_on_conversation_scroll", None)
        if handler is not None:
            handler(old_value, new_value)
