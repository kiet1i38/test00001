"""Viewport culling and shared decoded-media budget regression tests."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

from PIL import Image as PILImage

import m_tui.app as app_module
from m_tui.app import ConversationView, MessageWidget, MessengerApp
from m_tui.media import poster_cache_path, store_in_cache
from m_tui.models import Conversation, Message


class _Backend:
    def __init__(
        self,
        messages: dict[str, list[Message]],
        attachments: dict[tuple[str, str], Path],
    ) -> None:
        self.message_data = messages
        self.attachments = attachments
        self.downloads: list[tuple[str, str]] = []

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def conversations(self) -> list[Conversation]:
        return [Conversation(thread, thread, "") for thread in self.message_data]

    async def messages(self, thread_id: str) -> list[Message]:
        return list(self.message_data.get(thread_id, []))

    async def download(self, thread_id: str, attachment_id: str, path: str) -> None:
        self.downloads.append((thread_id, attachment_id))
        await asyncio.sleep(0)
        shutil.copyfile(self.attachments[(thread_id, attachment_id)], path)

    async def send(self, thread_id: str, text: str) -> None:
        pass

    async def reply(self, thread_id: str, message_id: str, text: str) -> None:
        pass

    async def react(self, thread_id: str, message_id: str, emoji: str) -> None:
        pass

    async def unsend(self, thread_id: str, message_id: str) -> None:
        pass

    async def send_attachment(self, thread_id: str, path: str, *, image: bool) -> None:
        pass


def _jpeg(path: Path, size: tuple[int, int] = (320, 240), color=(40, 80, 120)) -> Path:
    image = PILImage.new("RGB", size, color)
    image.save(path, format="JPEG")
    return path


def _photo_backend(root: Path, counts: dict[str, int], size=(320, 240)):
    messages: dict[str, list[Message]] = {}
    attachments: dict[tuple[str, str], Path] = {}
    for thread, count in counts.items():
        rows = []
        for index in range(count):
            attachment_id = f"a{index}"
            path = _jpeg(root / f"{thread}-{index}.jpg", size, (index % 255, 80, 120))
            attachments[(thread, attachment_id)] = path
            rows.append(
                Message(
                    sender="Ann",
                    text=f"Shared a file: {index}.jpg",
                    id=f"m{index}",
                    attachment_id=attachment_id,
                    attachment_kind="image",
                    attachment_size=path.stat().st_size,
                )
            )
        messages[thread] = rows
    return _Backend(messages, attachments)


def _app(backend: _Backend) -> MessengerApp:
    app = MessengerApp(backend, demo=True, inline_audio_output="null")
    app.AUTO_REFRESH_SECONDS = 60.0
    return app


async def _until(pilot, predicate, timeout: float = 12.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause(0.04)
            await asyncio.sleep(0.01)


async def _open(app: MessengerApp, pilot, thread: str = "t1") -> None:
    await pilot.pause(0.1)
    await app._open_conversation(thread)
    await _until(pilot, lambda: app._conversation_state.rendered_thread_id == thread)


def _visible_media(app: MessengerApp) -> list[MessageWidget]:
    view = app.query_one("#conversation", ConversationView)
    viewport = view.scrollable_content_region
    return [
        widget
        for widget in app._resources._message_widgets.values()
        if widget.message.attachment_id
        and (widget.message.attachment_kind or "file") in {"image", "video"}
        and widget.region.overlaps(viewport)
    ]


def _mounted_count(app: MessengerApp) -> int:
    return sum(
        widget._image_widget is not None and widget._image_widget.is_mounted
        for widget in app._resources._message_widgets.values()
    )


async def _wait_visible(pilot, app: MessengerApp) -> None:
    await _until(
        pilot,
        lambda: bool(_visible_media(app))
        and all(
            widget._image_widget is not None and widget._image_widget.is_mounted
            for widget in _visible_media(app)
        ),
    )
    await pilot.pause(0.25)


async def _settle(pilot, app: MessengerApp) -> None:
    await _until(
        pilot,
        lambda: not app._downloads.media_queue
        and not app._downloads.media_loading
        and not app._media_state.media_image_loading
        and not app._media_state.media_revalidating,
    )
    await pilot.pause(0.35)


async def _scroll(pilot, app: MessengerApp, fraction: float) -> None:
    view = app.query_one("#conversation", ConversationView)
    view.release_anchor()
    view.scroll_to(y=int(view.max_scroll_y * fraction), animate=False)
    await pilot.pause(0.15)
    await _wait_visible(pilot, app)
    await _settle(pilot, app)


async def test_150_photos_idle_culled_and_visible_at_all_positions(tmp_path, monkeypatch):
    backend = _photo_backend(tmp_path, {"t1": 150})
    decodes = 0
    original_load = app_module.load_display_image

    def counted_load(*args, **kwargs):
        nonlocal decodes
        decodes += 1
        return original_load(*args, **kwargs)

    monkeypatch.setattr("m_tui.app.load_display_image", counted_load)
    app = _app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await _wait_visible(pilot, app)
        await _settle(pilot, app)
        assert len(backend.downloads) < 40
        assert decodes < 40
        downloaded_indices = [int(attachment[1:]) for _, attachment in backend.downloads]
        assert min(downloaded_indices) >= 50
        assert _mounted_count(app) < 40

        settled_decodes = decodes
        for _ in range(30):
            await pilot.pause(0.1)
            assert _mounted_count(app) < 40
        assert decodes == settled_decodes

        for fraction in (0.0, 0.5, 1.0):
            await _scroll(pilot, app, fraction)
            assert all(
                widget._image_widget is not None and widget._image_widget.is_mounted
                for widget in _visible_media(app)
            )
            assert _mounted_count(app) < 40


async def test_scroll_away_and_back_reuses_decodes_and_preserves_row(tmp_path, monkeypatch):
    backend = _photo_backend(tmp_path, {"t1": 60})
    decodes = 0
    original_load = app_module.load_display_image

    def counted_load(*args, **kwargs):
        nonlocal decodes
        decodes += 1
        return original_load(*args, **kwargs)

    monkeypatch.setattr("m_tui.app.load_display_image", counted_load)
    app = _app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await _wait_visible(pilot, app)
        await _settle(pilot, app)
        view = app.query_one("#conversation", ConversationView)
        target = _visible_media(app)[0]
        target_key = target.widget_key
        target_y = target.region.y

        await _scroll(pilot, app, 0.0)
        downloads_before_return = len(backend.downloads)
        decodes_before_return = decodes
        await _scroll(pilot, app, 1.0)
        assert len(backend.downloads) == downloads_before_return
        assert decodes == decodes_before_return
        assert app._resources._message_widgets[target_key].region.y == target_y
        assert view.scroll_y == view.max_scroll_y


async def test_fast_fling_does_not_download_unmounted_middle(tmp_path):
    backend = _photo_backend(tmp_path, {"t1": 150})
    app = _app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await _wait_visible(pilot, app)
        await _settle(pilot, app)
        await _scroll(pilot, app, 0.0)
        downloaded = {int(attachment[1:]) for _, attachment in backend.downloads}
        assert downloaded
        mounted_indices = [
            int(key[1][1:]) for key in app._history_state.message_window.keys if key[1]
        ]
        lowest, highest = min(mounted_indices), max(mounted_indices)
        assert lowest > 0  # the oldest photos are outside the mounted window
        assert all(lowest <= index <= highest for index in downloaded)


async def test_chat_switch_and_back_has_no_repeated_work(tmp_path, monkeypatch):
    backend = _photo_backend(tmp_path, {"t1": 40, "t2": 40})
    decodes = 0
    original_load = app_module.load_display_image

    def counted_load(*args, **kwargs):
        nonlocal decodes
        decodes += 1
        return original_load(*args, **kwargs)

    monkeypatch.setattr("m_tui.app.load_display_image", counted_load)
    app = _app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot, "t1")
        await _wait_visible(pilot, app)
        await _settle(pilot, app)
        await _open(app, pilot, "t2")
        await _wait_visible(pilot, app)
        await _settle(pilot, app)
        downloads_before_return = len(backend.downloads)
        decodes_before_return = decodes
        await _open(app, pilot, "t1")
        await _wait_visible(pilot, app)
        await _settle(pilot, app)
        assert len(backend.downloads) == downloads_before_return
        assert decodes == decodes_before_return


async def test_wanted_items_may_exceed_byte_budget_without_loop(tmp_path, monkeypatch):
    backend = _photo_backend(tmp_path, {"t1": 3}, size=(100, 100))
    monkeypatch.setattr("m_tui.app.MAX_DECODED_IMAGE_BYTES", 1000)
    decodes = 0
    original_load = app_module.load_display_image

    def counted_load(*args, **kwargs):
        nonlocal decodes
        decodes += 1
        return original_load(*args, **kwargs)

    monkeypatch.setattr("m_tui.app.load_display_image", counted_load)
    app = _app(backend)
    async with app.run_test(size=(100, 32)) as pilot:
        await _open(app, pilot)
        await _wait_visible(pilot, app)
        await _settle(pilot, app)
        assert app._viewport_state.media_active
        assert all(key in app._media_state.media_images for key in app._viewport_state.media_active)
        assert sum(app._media_state.media_decoded_bytes.values()) > 1000
        settled_decodes = decodes
        await pilot.pause(1.0)
        assert decodes == settled_decodes
        assert not app._media_state.media_image_loading
        assert not app._downloads.media_queue


async def test_video_posters_are_culled_to_fixed_placeholders(tmp_path, monkeypatch):
    photo = _jpeg(tmp_path / "poster-source.jpg", (320, 240))
    messages = []
    attachments = {}
    for index in range(50):
        attachment_id = f"v{index}"
        messages.append(
            Message(
                sender="Ann",
                text=f"Shared a video: {index}.mp4",
                id=f"m{index}",
                attachment_id=attachment_id,
                attachment_kind="video",
            )
        )
        store_in_cache("t1", attachment_id, b"\x00\x00\x00\x18ftypmp42" + bytes([index]))
        poster_cache_path("t1", attachment_id).write_bytes(photo.read_bytes())
    backend = _Backend({"t1": messages}, attachments)
    monkeypatch.setattr("m_tui.app.probe_video_duration", lambda path: 1.0)
    monkeypatch.setattr("m_tui.app.ffmpeg_available", lambda: True)
    app = _app(backend)
    async with app.run_test(size=(125, 65)) as pilot:
        await _open(app, pilot)
        await _wait_visible(pilot, app)
        await _settle(pilot, app)
        assert app._media_state.media_poster_images
        assert len(app._media_state.media_poster_images) < 40
        bottom_key = app._current_messages[-1].id
        bottom_widget = next(
            widget for widget in app._resources._message_widgets.values()
            if widget.message_id == bottom_key
        )
        await _scroll(pilot, app, 0.0)
        assert bottom_widget._image_widget is None
        assert bottom_widget._media_placeholder is not None
        assert bottom_widget._media_placeholder.styles.height is not None
        assert _mounted_count(app) < 40
        assert not backend.downloads
