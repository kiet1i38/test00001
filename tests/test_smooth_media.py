"""Deterministic regressions for stable media boxes and renderer preparation."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import re
import shutil
import stat
import threading
import time
import traceback
from pathlib import Path

import pytest
from PIL import Image as PILImage
from textual.geometry import Region
from textual.screen import Screen
from textual.widget import Widget
from textual.widgets import Static

import m_tui.app as app_module
from m_tui.app import ConversationView, ImageWidget, MessengerApp, MessageWidget
from m_tui.media import MediaSizeCache, media_cache_key, read_display_pixel_size
from m_tui.media_render import PreparedSegmentRenderable, PreparedTGPRenderable
from m_tui.media_size import UNKNOWN_MEDIA_PIXEL_SIZE, media_cell_box
from m_tui.models import Conversation, Message


class _Backend:
    def __init__(self, messages: list[Message], photos: dict[str, Path]) -> None:
        self.rows = messages
        self.photos = photos
        self.download_started = asyncio.Event()
        self.download_release = asyncio.Event()
        self.download_release.set()

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def conversations(self) -> list[Conversation]:
        return [Conversation("thread", "Synthetic", "")]

    async def messages(self, thread_id: str) -> list[Message]:
        return list(self.rows)

    async def download(self, thread_id: str, attachment_id: str, path: str) -> None:
        self.download_started.set()
        await self.download_release.wait()
        shutil.copyfile(self.photos[attachment_id], path)


def _photo(path: Path, size: tuple[int, int] = (1200, 900), *, orientation: int = 1) -> Path:
    image = PILImage.effect_noise(size, 32).convert("RGB")
    exif = image.getexif()
    exif[0x0112] = orientation
    image.save(path, format="JPEG", exif=exif)
    return path


def _message(*, known: bool = True, size: tuple[int, int] = (1200, 900)) -> Message:
    return Message(
        sender="Synthetic",
        text="Shared an image: synthetic.jpg",
        id="message",
        attachment_id="attachment",
        attachment_kind="image",
        attachment_width=size[0] if known else 0,
        attachment_height=size[1] if known else 0,
    )


def _app(backend: _Backend) -> MessengerApp:
    app = MessengerApp(backend, demo=True, inline_audio_output="null")
    app.AUTO_REFRESH_SECONDS = 60.0
    return app


async def _until(pilot, predicate, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause(0.01)
            await asyncio.sleep(0.005)


async def _open(app: MessengerApp, pilot) -> MessageWidget:
    await pilot.pause(0.1)
    await app._open_conversation("thread")
    await _until(pilot, lambda: app._conversation_state.rendered_thread_id == "thread")
    await _until(pilot, lambda: bool(app._resources._message_widgets))
    return next(iter(app._resources._message_widgets.values()))


def test_size_cache_is_atomic_bounded_and_corruption_tolerant(tmp_path) -> None:
    first = media_cache_key("thread", "first")
    second = media_cache_key("thread", "second")
    third = media_cache_key("thread", "third")
    cache = MediaSizeCache(tmp_path, max_entries=2)
    assert cache.put(first, 1200, 900)
    assert cache.put(second, 900, 1200)
    assert cache.put(third, 4000, 200)
    cache.flush()
    assert stat.S_IMODE(cache.path.stat().st_mode) == 0o600
    payload = json.loads(cache.path.read_text(encoding="utf-8"))
    assert set(payload) == {second, third}
    assert all(len(value) == 2 for value in payload.values())
    assert MediaSizeCache(tmp_path, max_entries=2).load() == {
        second: (900, 1200),
        third: (4000, 200),
    }
    cache.path.write_text("{not json", encoding="utf-8")
    assert MediaSizeCache(tmp_path).load() == {}
    cache.path.unlink()
    assert MediaSizeCache(tmp_path).load() == {}


def test_header_dimensions_are_upright_without_pixel_decode(tmp_path, monkeypatch) -> None:
    path = _photo(tmp_path / "rotated.jpg", orientation=6)

    def fail_load(self):
        raise AssertionError("header read decoded pixels")

    monkeypatch.setattr(PILImage.Image, "load", fail_load)
    assert read_display_pixel_size(path) == (900, 1200)


async def test_known_box_arrival_cull_failure_and_retry_have_zero_layouts(
    tmp_path, monkeypatch
) -> None:
    path = _photo(tmp_path / "photo.jpg")
    backend = _Backend([_message()], {"attachment": path})
    backend.download_release.clear()
    app = _app(backend)
    async with app.run_test(size=(100, 40)) as pilot:
        widget = await _open(app, pilot)
        await asyncio.wait_for(backend.download_started.wait(), timeout=2)
        expected = media_cell_box((1200, 900), app._media_available_width(), 16)
        assert widget._media_cell_size == expected
        placeholder = widget._media_placeholder
        assert placeholder is not None
        assert placeholder in widget.query(Static)
        assert "Loading photo" in placeholder.content.plain
        height_before = widget.region.height

        layouts = 0
        layout_stacks: list[str] = []
        real_refresh_layout = Screen._refresh_layout

        def counting_refresh_layout(self, *args, **kwargs):
            nonlocal layouts
            layouts += 1
            layout_stacks.append("".join(traceback.format_stack(limit=30)))
            return real_refresh_layout(self, *args, **kwargs)

        monkeypatch.setattr(Screen, "_refresh_layout", counting_refresh_layout)
        real_widget_refresh = Widget.refresh

        def recording_widget_refresh(self, *args, **kwargs):
            if kwargs.get("layout"):
                layout_stacks.append(
                    f"{self!r}\n" + "".join(traceback.format_stack(limit=30))
                )
            return real_widget_refresh(self, *args, **kwargs)

        monkeypatch.setattr(Widget, "refresh", recording_widget_refresh)
        backend.download_release.set()
        key = media_cache_key("thread", "attachment")
        await _until(
            pilot,
            lambda: key in app._media_state.media_images
            and widget._image_widget is not None
            and widget._image_widget._renderable is not None,
        )
        assert widget._media_cell_size == expected
        assert widget.region.height == height_before
        assert isinstance(widget._image_widget._renderable, PreparedSegmentRenderable)
        assert layouts == 0, layout_stacks

        app._viewport_state.media_wanted.clear()
        app._viewport_state.media_active.clear()
        app._viewport_state.media_active_widgets.clear()
        app._media_state.media_images.pop(key, None)
        app._controllers.presentation._update_media_widget(widget)
        assert widget._media_placeholder is not None
        assert widget._media_cell_size == expected

        app._downloads.media_failed.add(key)
        app._downloads.media_errors[key] = "synthetic failure"
        app._controllers.presentation._update_media_widget(widget)
        assert "Press o to retry" in widget._media_placeholder.content.plain
        assert widget._media_cell_size == expected

        app._downloads.media_failed.discard(key)
        app._downloads.media_retry_pending[key] = ("thread", "attachment")
        app._controllers.presentation._update_media_widget(widget)
        assert "Loading photo" in widget._media_placeholder.content.plain
        assert widget._media_cell_size == expected
        await pilot.pause(0.05)
        assert layouts == 0


async def test_album_arrival_has_zero_layouts(tmp_path, monkeypatch) -> None:
    photos = {
        "first": _photo(tmp_path / "first.jpg"),
        "second": _photo(tmp_path / "second.jpg"),
    }
    messages = [
        Message(
            sender="Synthetic",
            text="Shared an image: synthetic.jpg",
            id="album",
            attachment_id=attachment_id,
            attachment_kind="image",
            attachment_width=1200,
            attachment_height=900,
        )
        for attachment_id in photos
    ]
    backend = _Backend(messages, photos)
    backend.download_release.clear()
    app = _app(backend)
    async with app.run_test(size=(100, 40)) as pilot:
        await _open(app, pilot)
        await asyncio.wait_for(backend.download_started.wait(), timeout=2)
        widgets = list(app._resources._message_widgets.values())
        assert len(widgets) == 2
        heights = [widget.region.height for widget in widgets]
        layouts = 0
        real_refresh_layout = Screen._refresh_layout

        def counting_refresh_layout(self, *args, **kwargs):
            nonlocal layouts
            layouts += 1
            return real_refresh_layout(self, *args, **kwargs)

        monkeypatch.setattr(Screen, "_refresh_layout", counting_refresh_layout)
        backend.download_release.set()
        keys = {
            attachment_id: media_cache_key("thread", attachment_id)
            for attachment_id in photos
        }

        def arrived() -> bool:
            return all(
                keys[widget.message.attachment_id] in app._media_state.media_images
                and widget._image_widget is not None
                and widget._image_widget._renderable is not None
                for widget in widgets
            )

        await _until(pilot, arrived)
        await pilot.pause(0.05)
        assert [widget.region.height for widget in widgets] == heights
        assert layouts == 0


@pytest.mark.parametrize("pinned", [False, True])
async def test_visible_correction_waits_for_idle_and_preserves_row(
    tmp_path, pinned: bool
) -> None:
    size = (4000, 200)
    path = _photo(tmp_path / "panorama.jpg", size=size)
    photo = _message(known=False)
    text = [
        Message(sender="Synthetic", text=f"line {index}", id=f"line-{index}")
        for index in range(30)
    ]
    backend = _Backend(
        (text + [photo]) if pinned else ([photo] + text),
        {"attachment": path},
    )
    app = _app(backend)
    async with app.run_test(size=(100, 40)) as pilot:
        await _open(app, pilot)
        widget = next(
            item for item in app._resources._message_widgets.values() if item.message.attachment_id
        )
        view = app.query_one("#conversation", ConversationView)
        if not pinned:
            view.release_anchor()
            view.scroll_to(y=0, animate=False)
        await pilot.pause(0.1)
        estimated = media_cell_box(
            UNKNOWN_MEDIA_PIXEL_SIZE, app._media_available_width(), 16
        )
        assert widget._media_cell_size == estimated
        row_before = widget.region.y
        bottom_before = widget.region.bottom
        key = media_cache_key("thread", "attachment")
        await _until(pilot, lambda: key in app._media_state.media_images)
        assert widget._media_cell_size == estimated
        expected = media_cell_box(size, app._media_available_width(), 16)
        assert expected != estimated
        await _until(pilot, lambda: widget._media_cell_size == expected, timeout=3)
        await pilot.pause(0.1)
        if pinned:
            assert view.scroll_y >= view.max_scroll_y
            assert abs(widget.region.bottom - bottom_before) <= 1
        else:
            assert abs(widget.region.y - row_before) <= 1


async def test_above_below_and_visible_correction_policy(tmp_path, monkeypatch) -> None:
    path = _photo(tmp_path / "photo.jpg")
    backend = _Backend([_message(known=False)], {"attachment": path})
    app = _app(backend)
    async with app.run_test(size=(100, 40)) as pilot:
        widget = await _open(app, pilot)
        view = app.query_one("#conversation", ConversationView)
        view.release_anchor()
        key = media_cache_key("thread", "attachment")
        item_key = app._controllers.media_layout._media_item_key(key, widget.widget_key)
        old = (20, 16)
        new = (30, 2)
        app._viewport_state.media_cell_sizes[item_key] = old
        real_region = app._view_region
        fake_region = Region(0, -20, 20, 16)

        def region_while_above(candidate):
            return fake_region if candidate is widget else real_region(candidate)

        monkeypatch.setattr(app, "_view_region", region_while_above)
        assert app._controllers.media_layout._correct_media_box(item_key, old, new) == new
        assert app._viewport_state.media_cell_sizes[item_key] == new

        app._viewport_state.media_cell_sizes[item_key] = old
        viewport = view.scrollable_content_region.height or view.content_region.height
        fake_region = Region(0, viewport + 10, 20, 16)
        assert app._controllers.media_layout._correct_media_box(item_key, old, new) == new

        app._viewport_state.media_cell_sizes[item_key] = old
        fake_region = Region(0, 0, 20, 16)
        assert app._controllers.media_layout._correct_media_box(item_key, old, new) == old
        assert app._viewport_state.pending_media_boxes[item_key] == new
        if app._media_box_timer is not None:
            app._media_box_timer.stop()
            app._media_box_timer = None
        app._viewport_state.pending_media_boxes.clear()


async def test_tgp_preparation_is_off_thread_atomic_and_reused(
    tmp_path, monkeypatch
) -> None:
    import textual_image.renderable.tgp as tgp

    path = _photo(tmp_path / "photo.jpg", size=(400, 300))
    backend = _Backend([_message(size=(400, 300))], {"attachment": path})
    app = _app(backend)
    monkeypatch.setattr(ImageWidget, "_Renderable", tgp.Image)
    preparation_threads: list[int] = []
    real_prepare = app_module.prepare_image_renderable

    def recording_prepare(*args, **kwargs):
        preparation_threads.append(threading.get_ident())
        return real_prepare(*args, **kwargs)

    monkeypatch.setattr(app_module, "prepare_image_renderable", recording_prepare)
    async with app.run_test(size=(100, 40)) as pilot:
        ui_thread = threading.get_ident()
        writes: list[str] = []
        write_threads: list[int] = []
        real_write = app._driver.write

        def recording_write(sequence: str) -> None:
            writes.append(sequence)
            write_threads.append(threading.get_ident())
            real_write(sequence)

        monkeypatch.setattr(app._driver, "write", recording_write)
        widget = await _open(app, pilot)
        await _until(
            pilot,
            lambda: widget._image_widget is not None
            and isinstance(widget._image_widget._renderable, PreparedTGPRenderable),
        )
        slot = widget._image_widget
        renderable = slot._renderable
        image_id = renderable.terminal_image_id
        assert preparation_threads
        assert ui_thread not in preparation_threads
        assert set(write_threads) == {ui_thread}

        def payloads() -> list[str]:
            return [sequence for sequence in writes if ",f=100," in sequence]

        transmitted = payloads()
        assert len(transmitted) == 1
        chunks = re.findall(
            r"\x1b_Gi=\d+,m=[01],f=100,q=2;([A-Za-z0-9+/=]*)\x1b\\",
            transmitted[0],
        )
        assert len(chunks) > 1
        assert all(0 < len(chunk) <= 4096 for chunk in chunks)
        assert f"a=p,i={image_id}," in transmitted[0]
        for _ in range(3):
            slot.refresh()
            await pilot.pause(0.03)
        assert payloads() == transmitted
        assert slot._renderable is renderable
        assert slot._renderable.terminal_image_id == image_id

        slot.set_media(None)
        assert any(
            f"a=d,d=I,i={image_id},q=2" in sequence for sequence in writes
        )


async def test_tgp_six_uploads_and_deletes_never_interleave(
    tmp_path, monkeypatch
) -> None:
    import textual_image.renderable.tgp as tgp

    app = _app(_Backend([], {}))
    async with app.run_test(size=(100, 40)) as pilot:
        images = [
            PILImage.effect_noise((1200, 900), 64 + index).convert("RGB")
            for index in range(6)
        ]
        image_ids = list(range(7100, 7106))
        prepared = await asyncio.gather(
            *(
                app_module.run_off_ui(
                    app_module.prepare_image_renderable,
                    image,
                    (43, 16),
                    tgp.Image,
                    image_id=image_id,
                )
                for image, image_id in zip(images, image_ids)
            )
        )
        assert all(item.tgp_sequence is not None for item in prepared)
        writes: list[str] = []
        write_threads: list[int] = []
        checks: list[int] = []
        monkeypatch.setattr(app._driver, "flush", lambda: None)

        def recording_write(sequence: str) -> None:
            writes.append(sequence)
            write_threads.append(threading.get_ident())

        monkeypatch.setattr(app._driver, "write", recording_write)
        monkeypatch.setattr(
            app, "_finish_image_preparation", lambda *args, **kwargs: None
        )
        ui_thread = threading.get_ident()
        for index, (image_id, item) in enumerate(zip(image_ids, prepared)):
            def current(index=index) -> bool:
                checks.append(index)
                return True

            app.call_after_refresh(
                app._controllers.terminal_images._transmit_prepared_tgp,
                object(),
                item,
                (index,),
                index,
                current,
            )
            app.call_after_refresh(
                app._controllers.terminal_images._write_terminal,
                app_module._safe_tgp_delete(7200 + index),
            )
        await pilot.pause(0.2)

        assert checks == [index for index in range(6) for _ in range(2)]
        assert set(write_threads) == {ui_thread}
        stream = "".join(writes)
        commands = re.findall(r"\x1b_G(.*?)\x1b\\", stream)
        active_id: int | None = None
        chunks: dict[int, list[str]] = {image_id: [] for image_id in image_ids}
        placements: set[int] = set()
        deletes: set[int] = set()

        def fields(command: str) -> tuple[dict[str, str], str]:
            parameters, separator, payload = command.partition(";")
            values = dict(
                part.split("=", 1) for part in parameters.split(",") if "=" in part
            )
            return values, payload if separator else ""

        for command in commands:
            values, payload = fields(command)
            command_id = int(values.get("i", "-1"))
            if active_id is not None:
                assert "m" in values and command_id == active_id, command[:120]
            if "m" in values:
                more = values["m"]
                if more == "1":
                    assert active_id is None or active_id == command_id
                    active_id = command_id
                else:
                    assert more == "0" and active_id == command_id
                    active_id = None
                chunks[command_id].append(payload)
            else:
                assert active_id is None, command[:120]
                if values.get("a") == "p":
                    placements.add(command_id)
                if values.get("a") == "d":
                    deletes.add(command_id)

        assert active_id is None
        assert set(chunks) == set(image_ids)
        assert placements == set(image_ids)
        assert deletes == set(range(7200, 7206))
        for image_id, item in zip(image_ids, prepared):
            assert chunks[image_id]
            payload = base64.b64decode("".join(chunks[image_id]))
            with PILImage.open(io.BytesIO(payload)) as decoded:
                decoded.load()
                assert decoded.format == "PNG"
                assert decoded.size == item.pixel_size
            containing_writes = [
                sequence
                for sequence in writes
                if re.search(rf"\x1b_Gi={image_id},m=[01],", sequence)
            ]
            assert len(containing_writes) == 1
            assert f"a=p,i={image_id}," in containing_writes[0]


async def test_shutdown_stops_callbacks_and_bounds_slow_size_flush(
    tmp_path, monkeypatch
) -> None:
    backend = _Backend(
        [Message(sender="Synthetic", text="line", id="message")], {}
    )
    app = _app(backend)
    errors: list[Exception] = []
    real_handle_exception = app._handle_exception

    def recording_handle_exception(error: Exception) -> None:
        errors.append(error)
        return real_handle_exception(error)

    monkeypatch.setattr(app, "_handle_exception", recording_handle_exception)
    flush_started = asyncio.Event()

    async def slow_flush() -> None:
        flush_started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(app, "_flush_media_size_cache", slow_flush)
    started = 0.0
    async with app.run_test(size=(100, 40)) as pilot:
        await _open(app, pilot)
        app._media_cull_timer = app.set_timer(0.05, app._controllers.viewport._media_cull_timer_fired)
        app._media_cull_max_timer = app.set_timer(0.05, app._controllers.viewport._media_cull_max_fired)
        app._media_box_timer = app.set_timer(0.05, app._controllers.media_layout._settle_media_boxes)
        app._media_size_flush_timer = app.set_timer(60, app._controllers.size_cache._media_size_flush_fired)
        app._window_trim_timer = app.set_timer(
            0.05,
            lambda: app._controllers.window_controller._trim_message_window_if_idle(
                "thread", app._history_state.window_trim_token
            ),
        )
        app._malloc_trim_timer = app.set_timer(0.05, app._controllers.memory._on_malloc_trim_timer)
        app._gc_dirty_timer = app.set_timer(0.05, app._controllers.memory._gc_on_dirty_timer)
        app._audio_timer = app.set_interval(0.05, app._controllers.playback._audio_tick)
        app._history_state.history_paint_pending.add("thread")
        app._resources._history_paint_timers["thread"] = app.set_timer(
            0.05, lambda: app._controllers.history_paint._expire_gated_history_paint("thread")
        )
        app.call_after_refresh(app._controllers.viewport._recompute_media_wanted)
        app.call_after_refresh(app._controllers.history_paint._continue_gated_history_paint, "thread")
        app.call_after_refresh(app._controllers.history._apply_history_hold, "thread")

        async def worker_continuation() -> None:
            await asyncio.sleep(0.05)
            app._controllers.viewport._recompute_media_wanted()
            app._controllers.history_paint._continue_gated_history_paint("thread")

        app.run_worker(
            worker_continuation(), name="synthetic-shutdown-continuation"
        )
        started = time.monotonic()

    elapsed = time.monotonic() - started
    assert flush_started.is_set()
    assert elapsed < 1.0, elapsed
    assert errors == []
    assert not app._timers
    assert not app._history_state.history_paint_pending
    for name in (
        "_refresh_timer",
        "_gc_dirty_timer",
        "_malloc_trim_timer",
        "_window_trim_timer",
        "_media_box_timer",
        "_media_size_flush_timer",
        "_media_cull_timer",
        "_media_cull_max_timer",
        "_audio_timer",
    ):
        assert getattr(app, name) is None, name

    # Direct invocation proves the guards also cover a view removed before the
    # app's own unmount handler, not only callbacks cancelled by the registry.
    app._controllers.viewport._media_cull_timer_fired()
    app._controllers.viewport._media_cull_max_fired()
    app._controllers.media_layout._settle_media_boxes()
    app._controllers.history_paint._continue_gated_history_paint("thread")
    app._controllers.history_paint._expire_gated_history_paint("thread")
    app._controllers.viewport._recompute_media_wanted()
    app._controllers.history._apply_history_hold("thread")
    app._controllers.viewport._remember_media_cell_sizes()
    app._controllers.playback._audio_tick()
    app._controllers.memory._on_malloc_trim_timer()
    app._controllers.memory._gc_on_dirty_timer()
    app._controllers.refresh._refresh_tick()
    assert app._history_paint_consistent("thread")
    assert errors == []
