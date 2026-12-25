"""Tests for the four speed fixes: typing layouts, first paint before
connecting, idle-time GC tuning, and photo decode memory."""

from __future__ import annotations

import asyncio
import gc
import shutil
import threading
import time
import weakref
from pathlib import Path

import pytest
from PIL import Image as PILImage
from rich.text import Text
from textual import events
from textual.screen import Screen
from textual.widgets import Input, Static

import m_tui.app as app_module
import textual_image._terminal as terminal
from m_tui import gc_tune
from m_tui.app import FixedWidthInput, MessengerApp, MessageWidget
from m_tui.media import (
    VIEWER_IMAGE_MAX_PX,
    inline_image_max_px,
    load_display_image,
    load_image_safely,
    malloc_trim,
    media_cache_key,
)
from m_tui.models import Conversation, HistoryResult, Message, RestoreResult


class FakeBackend:
    """Minimal in-memory backend with call tracking and a slow/failing start."""

    def __init__(self, *, start_delay: float = 0.0, start_error: Exception | None = None) -> None:
        self.conversation_data = [
            Conversation("alpha", "Alpha", "first conversation"),
            Conversation("beta", "Beta", "second conversation"),
        ]
        self.message_data: dict[str, list[Message]] = {
            "alpha": [Message("Ann", f"alpha message {i}", id=f"a{i}") for i in range(3)],
            "beta": [Message("Bob", f"beta message {i}", id=f"b{i}") for i in range(3)],
        }
        self.downloads: dict[str, Path] = {}
        self.start_delay = start_delay
        self.start_error = start_error
        self.started = False
        self.start_calls = 0
        self.close_calls = 0
        self.conversation_calls = 0
        self.active = 0
        self.max_active = 0

    async def start(self) -> None:
        self.start_calls += 1
        if self.start_delay:
            await asyncio.sleep(self.start_delay)
        if self.start_error is not None:
            raise self.start_error
        self.started = True

    async def close(self) -> None:
        self.close_calls += 1

    async def conversations(self) -> list[Conversation]:
        self.conversation_calls += 1
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(0)
            return list(self.conversation_data)
        finally:
            self.active -= 1

    async def messages(self, thread_id: str) -> list[Message]:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(0)
            return list(self.message_data.get(thread_id, []))
        finally:
            self.active -= 1

    async def download(self, thread_id: str, attachment_id: str, path: str) -> None:
        await asyncio.sleep(0)
        shutil.copy(self.downloads[attachment_id], path)

    async def send(self, thread_id: str, text: str) -> None:
        await asyncio.sleep(0)

    async def reply(self, thread_id: str, message_id: str, text: str) -> None:
        await asyncio.sleep(0)

    async def load_history(self, thread_id: str) -> HistoryResult:
        return HistoryResult("end")

    async def restore_history(self, thread_id: str, pin=None) -> RestoreResult:
        return RestoreResult("done")


def make_app(backend: FakeBackend, *, refresh: float = 60.0) -> MessengerApp:
    app = MessengerApp(backend)
    app.AUTO_REFRESH_SECONDS = refresh
    return app


async def settle(pilot, count: int = 3) -> None:
    for _ in range(count):
        await pilot.pause()


async def wait_until(pilot, predicate, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause()
            await asyncio.sleep(0.005)


def static_text(widget: Static) -> str:
    content = widget.content
    return content.plain if isinstance(content, Text) else str(content)


def status_text(app: MessengerApp) -> str:
    return static_text(app.query_one("#status", Static))


def _make_jpeg(path: Path, size: tuple[int, int], *, orientation: int | None = None) -> Path:
    img = PILImage.new("RGB", size, (80, 120, 160))
    if orientation is None:
        img.save(path, "JPEG", quality=85)
    else:
        exif = PILImage.Exif()
        exif[0x0112] = orientation
        img.save(path, "JPEG", quality=85, exif=exif)
    return path


# ============================================================
# Fix 1: typing must not request a screen layout
# ============================================================


async def test_typing_causes_zero_screen_layouts(monkeypatch) -> None:
    app = make_app(FakeBackend())
    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await app._open_conversation("alpha")
        await settle(pilot)
        composer = app.query_one("#composer", Input)
        composer.focus()
        await settle(pilot)

        layouts = 0
        real_refresh_layout = Screen._refresh_layout

        def counting_refresh_layout(self, *args, **kwargs):
            nonlocal layouts
            layouts += 1
            return real_refresh_layout(self, *args, **kwargs)

        monkeypatch.setattr(Screen, "_refresh_layout", counting_refresh_layout)
        for ch in "abcdefghijklmnopqrst":
            await pilot.press(ch)
        assert composer.value == "abcdefghijklmnopqrst"
        assert layouts == 0, f"{layouts} screen layouts for 20 typed keys"


async def test_long_text_scrolls_paste_and_click_still_work() -> None:
    app = make_app(FakeBackend())
    async with app.run_test(size=(60, 30)) as pilot:
        await settle(pilot)
        await app._open_conversation("alpha")
        await settle(pilot)
        composer = app.query_one("#composer", Input)
        composer.focus()
        long_text = "word " * 40  # 200 chars, far wider than the field
        for ch in long_text:
            await pilot.press(ch)
        await settle(pilot)
        assert composer.value == long_text
        # The visible text scrolled so the cursor at the end stays on screen.
        assert composer.scroll_x > 0
        cursor_x = composer.cursor_screen_offset.x
        assert composer.region.x <= cursor_x < composer.region.right
        # A mouse click places the cursor back inside the field.
        await pilot.click("#composer", offset=(2, 0))
        await settle(pilot)
        assert 0 <= composer.cursor_position < len(long_text)
        # Paste still inserts at the cursor.
        composer.post_message(events.Paste("PASTED"))
        await settle(pilot)
        assert "PASTED" in composer.value


async def test_search_field_is_layout_free_and_still_filters() -> None:
    app = make_app(FakeBackend())
    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        search = app.query_one("#search", Input)
        assert isinstance(search, FixedWidthInput)
        search.focus()
        for ch in "alp":
            await pilot.press(ch)
        await settle(pilot)
        assert search.value == "alp"
        visible = [c for c in app._conversation_state.visible_conversations]
        assert [c.id for c in visible] == ["alpha"]


# ============================================================
# Fix 2: first paint before connecting
# ============================================================


async def test_first_paint_before_slow_start() -> None:
    backend = FakeBackend(start_delay=1.5)
    app = make_app(backend)
    started_at = time.monotonic()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        paint_at = time.monotonic() - started_at
        # The UI is already up while the backend is still starting.
        assert app._lifecycle.ui_ready
        assert not backend.started
        assert paint_at < 1.5, f"first paint took {paint_at:.2f}s"
        shown = status_text(app)
        assert "Connecting" in shown or "Refreshing" in shown
        # The welcome content is mounted and the inbox has focus.
        assert app.focused is not None
        conversation = app.query_one("#conversation")
        assert any("Select a conversation" in static_text(s) for s in conversation.query(Static))
        # The first refresh completes only after the slow start finishes.
        await wait_until(pilot, lambda: backend.started and bool(app._conversation_state.conversations), timeout=8)
        assert backend.conversation_calls == 1
        assert backend.start_calls == 1


async def test_first_refresh_failure_shows_error() -> None:
    backend = FakeBackend(start_error=RuntimeError("sign-in required"))
    app = make_app(backend)
    async with app.run_test(size=(100, 30)) as pilot:
        await wait_until(pilot, lambda: "Refresh failed" in status_text(app), timeout=8)
        shown = status_text(app)
        assert "sign-in required" in shown
        assert "Ctrl+r" in shown


async def test_quit_during_slow_start_is_clean() -> None:
    backend = FakeBackend(start_delay=1.5)
    app = make_app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause(0.3)
        assert not backend.started
        await pilot.press("ctrl+q")
    # run_test re-raises app tracebacks; reaching here means a clean exit.
    assert backend.close_calls == 1
    assert app.close_error is None


async def test_polling_never_overlaps_the_first_refresh() -> None:
    backend = FakeBackend(start_delay=1.0)
    app = make_app(backend, refresh=0.2)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        # Manual refreshes during the slow start must not start a second one.
        for _ in range(5):
            await app.action_refresh()
        # Still only the first refresh in flight (inside backend.start).
        assert backend.start_calls == 1
        assert backend.conversation_calls == 0
        # After the first refresh finishes, polling runs sequentially.
        await wait_until(pilot, lambda: backend.conversation_calls >= 3, timeout=10)
        await pilot.pause(0.5)
        assert backend.max_active == 1, "two backend calls ran in parallel"


# ============================================================
# Fix 3: idle-time GC tuning
# ============================================================


def test_gc_tune_module_cycle(monkeypatch) -> None:
    """install/dirty/collect/freeze/unfreeze/restore stay balanced.

    Note: CPython 3.12 freezes a few hundred startup objects before any
    code runs, and gc.unfreeze() thaws *all* frozen objects (there is no
    selective thaw).  The design requires unfreeze on every chat switch,
    so the counts below are asserted absolutely (unfreeze empties the
    permanent generation) rather than against the startup baseline.
    """
    before_threshold = gc.get_threshold()
    try:
        gc_tune.install()
        assert gc.get_threshold()[0] == gc_tune.GEN0_THRESHOLD
        # Clean heap: nothing to collect, even when idle.
        monkeypatch.setattr(gc_tune, "_last_input", 0.0)
        assert gc_tune.maybe_collect() is False
        # Dirty but fresh input means not idle: no collection.
        assert gc_tune.mark_dirty() is True
        assert gc_tune.mark_dirty() is False  # no repeated transition
        gc_tune.note_input()
        assert gc_tune.maybe_collect() is False
        # Busy (scroll/typing/playback) never collects, even when idle+dirty.
        monkeypatch.setattr(gc_tune, "_last_input", 0.0)
        assert gc_tune.maybe_collect(busy=True) is False
        assert gc_tune.is_dirty()
        # Idle + dirty: collect + freeze, and the flag clears.
        assert gc_tune.maybe_collect() is True
        assert gc.get_freeze_count() > 0
        assert not gc_tune.is_dirty()
        # Clean again: further polls collect nothing.
        assert gc_tune.maybe_collect() is False
        # Widget churn below the threshold does not dirty the heap.
        assert gc_tune.note_widget_churn(gc_tune.WIDGET_CHURN_DIRTY - 1) is False
        assert not gc_tune.is_dirty()
        # Reaching the threshold dirties it (one transition only).
        assert gc_tune.note_widget_churn(1) is True
        assert gc_tune.note_widget_churn(1) is False
        # A chat switch unfreezes so the closed chat can be freed.
        gc_tune.on_chat_switch()
        assert gc.get_freeze_count() == 0
        # The next idle collection freezes again and clears the flag.
        assert gc_tune.maybe_collect() is True
        assert gc.get_freeze_count() > 0
        assert not gc_tune.is_dirty()
    finally:
        gc_tune.restore()
    assert gc.get_threshold() == before_threshold
    # Nothing the module froze is left behind.
    assert gc.get_freeze_count() == 0


def test_objects_created_after_freeze_are_collectable(monkeypatch) -> None:
    """Freezing must not pin later garbage: normal gen2 collections still
    free objects created after the freeze."""

    class Tracked:
        pass

    monkeypatch.setattr(gc_tune, "_last_input", 0.0)
    gc_tune.install()
    monkeypatch.setattr(gc_tune, "_last_input", 0.0)  # install resets it
    try:
        gc_tune.mark_dirty()
        assert gc_tune.maybe_collect() is True  # heap is now frozen
        assert gc.get_freeze_count() > 0
        obj = Tracked()
        ref = weakref.ref(obj)
        del obj
        gc.collect(2)  # an ordinary full collection, no unfreeze
        assert ref() is None, "post-freeze garbage was pinned by the freeze"
    finally:
        gc_tune.restore()


async def test_app_collects_when_idle_and_restores_on_exit() -> None:
    before_threshold = gc.get_threshold()
    before_freeze = gc.get_freeze_count()
    app = make_app(FakeBackend())
    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        await app._open_conversation("alpha")
        await settle(pilot)
        composer = app.query_one("#composer", Input)
        composer.focus()
        # A typing burst keeps resetting the idle clock.
        for ch in "abcdefgh":
            await pilot.press(ch)
        # Once quiet, the 1 s tick collects + freezes the heap.  (An idle
        # collect freezes the whole tracked heap, far above any baseline.)
        await wait_until(pilot, lambda: gc.get_freeze_count() > before_freeze, timeout=10)
        assert gc.get_threshold()[0] == gc_tune.GEN0_THRESHOLD
    # Exit restored the interpreter defaults and thawed what the app froze.
    assert gc.get_threshold() == before_threshold
    assert gc.get_freeze_count() == 0


async def test_chat_switches_free_closed_chat_widgets(monkeypatch) -> None:
    """Closed chats' widgets must actually die, and live counts stay flat.

    gc.get_objects() omits frozen objects, so liveness is measured two ways:
    weakrefs to the widgets of the chat just left must all die after one
    idle collect, and live MessageWidget counts (taken after a thaw +
    collect so frozen objects are visible too) are compared same-parity
    (alpha with alpha, beta with beta) across 10 switches.
    """
    monkeypatch.setattr(gc_tune, "IDLE_SECONDS", 0.0)
    backend = FakeBackend()
    backend.message_data = {
        "alpha": [Message("Ann", f"alpha {i}", id=f"a{i}") for i in range(30)],
        "beta": [Message("Bob", f"beta {i}", id=f"b{i}") for i in range(30)],
    }
    app = make_app(backend)
    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        # Prime with one open chat so every iteration has a chat to leave.
        await app._open_conversation("alpha")
        await settle(pilot)
        leaving: list[weakref.ref] = [
            weakref.ref(w) for w in app._resources._message_widgets.values()
        ]
        counts: dict[str, list[int]] = {"alpha": [], "beta": []}
        for i in range(10):
            thread = "beta" if i % 2 == 0 else "alpha"
            await app._open_conversation(thread)
            await settle(pilot)
            # Drive the collect deterministically: disarm the app's own
            # one-shot timer (it may already have fired and collected),
            # ensure the heap is dirty, then collect once.
            if app._gc_dirty_timer is not None:
                app._gc_dirty_timer.stop()
                app._gc_dirty_timer = None
            gc_tune.mark_dirty()
            assert gc_tune.maybe_collect() is True
            await settle(pilot)
            # Thaw + collect so anything released during the settle dies
            # too, then assert real liveness via weakrefs.
            gc_tune.on_chat_switch()
            gc.collect()
            assert leaving, "no widgets captured for the previous chat"
            alive = [ref() for ref in leaving if ref() is not None]
            assert not alive, f"{len(alive)} closed-chat widgets still alive"
            # Count live widgets with everything thawed, same-parity compare.
            live = sum(1 for o in gc.get_objects() if isinstance(o, MessageWidget))
            counts[thread].append(live)
            leaving = [weakref.ref(w) for w in app._resources._message_widgets.values()]
        for thread, values in counts.items():
            assert len(values) == 5
            assert len(set(values)) == 1, f"{thread} live widget counts grew: {values}"


async def test_idle_polls_without_dirty_run_zero_collections(monkeypatch) -> None:
    """With the dirty flag cleared, simulated idle polls collect nothing."""
    full_collects: list[int] = []

    def on_gc(phase, info):
        if phase == "stop" and info["generation"] == 2:
            full_collects.append(info["generation"])

    gc.callbacks.append(on_gc)
    try:
        app = make_app(FakeBackend())
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(pilot)
            assert not gc_tune.is_dirty()
            # Six simulated idle polls with nothing dirty: zero collections.
            for _ in range(6):
                before = len(full_collects)
                app._controllers.memory._gc_on_dirty_timer()
                assert len(full_collects) == before
                await pilot.pause()
            assert full_collects == []
            # Opening a chat dirties the heap; one poll collects exactly once.
            monkeypatch.setattr(gc_tune, "IDLE_SECONDS", 0.0)
            await app._open_conversation("alpha")
            await settle(pilot)
            assert gc_tune.is_dirty()
            app._controllers.memory._gc_on_dirty_timer()
            await settle(pilot)
            assert len(full_collects) >= 1
            assert not gc_tune.is_dirty()
            # The collect cleared the flag: five more polls collect nothing.
            settled_count = len(full_collects)
            for _ in range(5):
                before = len(full_collects)
                app._controllers.memory._gc_on_dirty_timer()
                assert len(full_collects) == before
                await pilot.pause()
            assert len(full_collects) == settled_count
    finally:
        gc.callbacks.remove(on_gc)


# ============================================================
# Fix 4: photo decode memory
# ============================================================


def test_jpeg_decodes_near_the_shown_size_with_draft(tmp_path) -> None:
    path = _make_jpeg(tmp_path / "big.jpg", (3000, 4000))
    box = inline_image_max_px()
    img = load_display_image(path)
    assert img.size[0] <= box[0] and img.size[1] <= box[1]
    # Near the shown size, not the old 1280x960 floor and not full resolution.
    assert img.size[0] * img.size[1] < (3000 * 4000) // 4
    # EXIF orientation is still applied; quarter turns swap the draft box.
    rotated = _make_jpeg(tmp_path / "rot.jpg", (4000, 3000), orientation=6)
    r = load_display_image(rotated)
    assert r.size[1] > r.size[0], f"EXIF orientation not applied: {r.size}"
    assert r.size[0] <= box[0] and r.size[1] <= box[1]


def test_jpeg_uses_draft_but_viewer_keeps_full_quality(tmp_path, monkeypatch) -> None:
    from PIL import JpegImagePlugin

    draft_calls: list[tuple[str, tuple[int, int]]] = []
    real_draft = JpegImagePlugin.JpegImageFile.draft

    def recording_draft(self, mode, size):
        draft_calls.append((mode, size))
        return real_draft(self, mode, size)

    monkeypatch.setattr(JpegImagePlugin.JpegImageFile, "draft", recording_draft)
    path = _make_jpeg(tmp_path / "big.jpg", (3000, 4000))
    load_display_image(path)
    assert draft_calls, "inline JPEG decode did not use Image.draft"

    # The 'o' popup path: full-quality decode from file, no draft, and the
    # same result as the pre-fix full decode + thumbnail.
    draft_calls.clear()
    viewer = load_display_image(
        path, VIEWER_IMAGE_MAX_PX[0], VIEWER_IMAGE_MAX_PX[1], draft=False
    )
    assert not draft_calls, "full-quality popup decode must not use draft"
    old = load_image_safely(path)
    old.thumbnail((VIEWER_IMAGE_MAX_PX[0], VIEWER_IMAGE_MAX_PX[1]), PILImage.Resampling.LANCZOS)
    assert viewer.size == old.size


def test_at_most_two_decodes_at_once(tmp_path, monkeypatch) -> None:
    paths = [
        _make_jpeg(tmp_path / f"p{i}.jpg", (3000, 4000)) for i in range(6)
    ]
    active = 0
    max_active = 0
    lock = threading.Lock()
    real_thumbnail = PILImage.Image.thumbnail

    def counting_thumbnail(self, *args, **kwargs):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            return real_thumbnail(self, *args, **kwargs)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(PILImage.Image, "thumbnail", counting_thumbnail)
    errors: list[Exception] = []

    def work(path: Path) -> None:
        try:
            load_display_image(path)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(p,)) for p in paths]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert 1 <= max_active <= 2, f"{max_active} concurrent decodes"


async def test_inline_decode_sized_to_shown_box_and_redecodes_on_growth(
    tmp_path, monkeypatch
) -> None:
    photo = _make_jpeg(tmp_path / "photo.jpg", (1600, 1200))
    backend = FakeBackend()
    backend.message_data = {
        "alpha": [
            Message(
                "Ann", "Shared an image: x", id="m1",
                attachment_id="att1", attachment_kind="image",
            )
        ],
    }
    backend.downloads = {"att1": photo}
    app = make_app(backend)
    decodes = 0
    real_load = app_module.load_display_image

    def counting_load(*args, **kwargs):
        nonlocal decodes
        decodes += 1
        return real_load(*args, **kwargs)

    monkeypatch.setattr(app_module, "load_display_image", counting_load)
    async with app.run_test(size=(110, 40)) as pilot:
        await settle(pilot)
        await app._open_conversation("alpha")
        key = media_cache_key("alpha", "att1")
        await wait_until(pilot, lambda: key in app._media_state.media_images, timeout=10)
        await settle(pilot)
        first_box = app._media_state.media_decode_box.get(key)
        first_size = app._media_state.media_images[key].size
        assert first_box is not None
        # Decoded near the shown size, not at full resolution.
        assert first_size[0] <= first_box[0] and first_size[1] <= first_box[1]
        assert first_size[0] < 1600 or first_size[1] < 1200
        first_decodes = decodes
        # No growth: re-checking changes nothing (no extra decodes).
        app._controllers.viewport._recompute_media_wanted()
        await settle(pilot)
        assert decodes == first_decodes
        # The terminal's cells grow: the stored picture is now too small.
        monkeypatch.setattr(terminal, "get_cell_size", lambda: terminal.CellSize(20, 40))
        app._controllers.viewport._recompute_media_wanted()
        await wait_until(pilot, lambda: decodes > first_decodes, timeout=10)
        await settle(pilot)
        new_box = app._media_state.media_decode_box.get(key)
        assert new_box is not None
        assert new_box[0] > first_box[0] or new_box[1] > first_box[1]
        new_size = app._media_state.media_images[key].size
        assert new_size[0] >= first_size[0] and new_size[1] >= first_size[1]
        # Once re-decoded at the new size it settles: no decode loop.
        settled = decodes
        app._controllers.viewport._recompute_media_wanted()
        await settle(pilot)
        app._controllers.viewport._recompute_media_wanted()
        await settle(pilot)
        assert decodes == settled


def test_malloc_trim_is_safe_and_rate_limited(monkeypatch) -> None:
    malloc_trim()  # never raises, on any platform
    calls: list[int] = []
    monkeypatch.setattr(app_module, "malloc_trim", lambda: calls.append(1))

    async def run() -> None:
        app = make_app(FakeBackend())
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            # A burst of evictions: one trim runs now, the rest arm one
            # trailing trim instead of being dropped.
            app._controllers.memory._schedule_malloc_trim()
            app._controllers.memory._schedule_malloc_trim()
            app._controllers.memory._schedule_malloc_trim()
            await pilot.pause(0.3)
            assert len(calls) == 1, "malloc_trim is not rate-limited"
            assert app._lifecycle.malloc_trim_pending, "no trailing trim armed"
            assert app._malloc_trim_task is not None, "task reference not kept"
            # Simulate the trailing timer after the rate window passed.
            if app._malloc_trim_timer is not None:
                app._malloc_trim_timer.stop()
                app._malloc_trim_timer = None
            monkeypatch.setattr(app, "_last_malloc_trim", 0.0)
            app._controllers.memory._on_malloc_trim_timer()
            await pilot.pause(0.3)
            assert len(calls) == 2, "the trailing trim was lost"
            assert not app._lifecycle.malloc_trim_pending
            task = app._malloc_trim_task
        # Shutdown cancels the kept task reference and stops the timers.
        assert app._malloc_trim_task is None
        assert app._malloc_trim_timer is None
        assert task is not None and task.done()

    asyncio.run(run())
