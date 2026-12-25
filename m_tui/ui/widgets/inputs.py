from __future__ import annotations

from textual import events
from textual.geometry import Size
from textual.reactive import Reactive
from textual.widgets import Input


class FixedWidthInput(Input):
    """Single-line input whose per-edit virtual_size update is layout-free.

    Textual's Input assigns ``virtual_size`` on every edit and that reactive
    requests a full screen layout.  A single-line field's width never depends
    on its content, so the layout is pure waste; cursor scrolling inside the
    field is driven by ``scroll_to_region`` and keeps working.
    """

    virtual_size = Reactive(Size(0, 0), layout=False)


_PASTE_KEYS = frozenset({"ctrl+v", "alt+v", "alt+shift+v", "alt+shift+V", "ctrl+shift+v"})


class ComposerInput(FixedWidthInput):
    """Single-line composer which enters message selection on Up."""

    async def _on_key(self, event: events.Key) -> None:
        if event.key == "up":
            handler = getattr(self.app, "_handle_composer_up", None)
            if handler is not None and handler(event):
                return
        elif event.key == "enter":
            handler = getattr(self.app, "_handle_composer_enter_key", None)
            if handler is not None and handler(event):
                return
        elif event.key in _PASTE_KEYS:
            handler = getattr(self.app, "_handle_ctrl_v", None)
            if handler is not None and handler(event):
                return
        elif event.key == "backspace" and self.value == "":
            handler = getattr(self.app, "_handle_composer_empty_backspace", None)
            if handler is not None and handler(event):
                return
        elif event.key == "tab":
            handler = getattr(self.app, "_handle_composer_tab", None)
            if handler is not None and handler(event):
                return
        await super()._on_key(event)

    def _on_paste(self, event: events.Paste) -> None:
        handler = getattr(self.app, "_handle_paste_event", None)
        if handler is not None and handler(event.text):
            event.stop()
            event.prevent_default()
            return

    def _on_mouse_down(self, event: events.MouseDown) -> None:
        handler = getattr(self.app, "_clear_selection_on_user_composer_focus", None)
        if handler is not None:
            handler()


class SearchInput(FixedWidthInput):
    """Inbox search field whose Up/Down move the conversation highlight."""

    async def _on_key(self, event: events.Key) -> None:
        if event.key in {"up", "down"}:
            handler = getattr(self.app, "_handle_search_move", None)
            if handler is not None and handler(event.key):
                return
        await super()._on_key(event)
