"""Regression tests for full-size photos and kitty image deletion."""

from __future__ import annotations

import re
from types import SimpleNamespace
from unittest import mock

import pytest
from PIL import Image as PILImage

from m_tui.app import ImageWidget, MessengerApp, _install_safe_tgp_cleanup
from m_tui.media_viewer import MediaViewer, MediaViewerResult, _ViewerImageWidget
from m_tui.models import Conversation


class _EmptyBackend:
    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def conversations(self) -> list[Conversation]:
        return []

    async def messages(self, thread_id: str) -> list:
        return []


def _viewer(image: PILImage.Image, **kwargs) -> MediaViewer:
    async def load(_key: str) -> PILImage.Image:
        return image

    kwargs.setdefault("cell_pixel_size", (10, 20))
    return MediaViewer(
        kind="photo", item_key="photo", photo_loader=load, **kwargs
    )


@pytest.mark.parametrize("window", [(80, 24), (125, 65)])
@pytest.mark.parametrize("dimensions", [(1200, 2670), (2670, 1200)])
async def test_photo_viewer_fits_popup_within_90_percent(window, dimensions):
    app = MessengerApp(_EmptyBackend(), demo=True, inline_audio_output="null")
    async with app.run_test(size=window) as pilot:
        await pilot.pause(0.1)
        viewer = _viewer(PILImage.new("RGB", dimensions, "navy"))
        await app.push_screen(viewer)
        await pilot.pause(0.25)
        region = viewer._media_widget.region
        popup = viewer.query_one("#viewer-container").region
        assert region.width > 0 and region.height > 0
        assert region.width <= window[0] * 0.9 + 1
        assert region.height <= window[1] * 0.9 + 1
        assert popup.x >= 0 and popup.y >= 0
        assert popup.right <= window[0] and popup.bottom <= window[1]
        await pilot.press("escape")


@pytest.mark.parametrize("window", [(80, 24), (125, 65)])
async def test_photo_viewer_small_photo_stops_at_2x(window):
    app = MessengerApp(_EmptyBackend(), demo=True, inline_audio_output="null")
    async with app.run_test(size=window) as pilot:
        await pilot.pause(0.1)
        viewer = _viewer(PILImage.new("RGB", (64, 48), "navy"))
        await app.push_screen(viewer)
        await pilot.pause(0.25)
        region = viewer._media_widget.region
        assert region.width * 10 <= 2 * 64 + 10
        assert region.height * 20 <= 2 * 48 + 20
        await pilot.press("escape")


async def test_photo_viewer_steps_and_returns_last_item() -> None:
    images = {
        "a": PILImage.new("RGB", (40, 30), "navy"),
        "b": PILImage.new("RGB", (40, 30), "darkred"),
        "c": PILImage.new("RGB", (40, 30), "darkgreen"),
    }

    async def load(key: str) -> PILImage.Image:
        return images[key]

    state = {"position": 0}

    async def step(delta: int):
        new_position = state["position"] + delta
        if not 0 <= new_position < len(images):
            return None
        state["position"] = new_position
        key = "abc"[new_position]
        return key, f"{new_position + 1}/3"

    app = MessengerApp(_EmptyBackend(), demo=True, inline_audio_output="null")
    results: list[MediaViewerResult] = []
    async with app.run_test(size=(80, 24)) as pilot:
        viewer = MediaViewer(
            kind="photo",
            item_key="a",
            photo_loader=load,
            position_text="1/3",
            on_step=step,
            cell_pixel_size=(10, 20),
        )
        await app.push_screen(viewer, results.append)
        await pilot.pause(0.2)
        await pilot.press("right")
        await pilot.pause(0.2)
        assert viewer._item_key == "b"
        assert "2/3" in viewer.query_one("#viewer-hint").content.plain
        await pilot.press("right")
        await pilot.pause(0.2)
        assert viewer._item_key == "c"
        await pilot.press("right")
        await pilot.pause(0.1)
        assert viewer._item_key == "c"
        await pilot.press("escape")
        await pilot.pause(0.2)
    assert results[-1].item_key == "c"


class _Driver:
    def __init__(self) -> None:
        self.writes: list[str] = []

    def write(self, value: str) -> None:
        self.writes.append(value)

    def flush(self) -> None:
        pass


def test_tgp_cleanup_is_id_scoped_and_clears_id():
    driver = _Driver()
    app = SimpleNamespace(_driver=driver)
    renderable = SimpleNamespace(terminal_image_id=42)
    _install_safe_tgp_cleanup(renderable, app)
    renderable.cleanup()
    renderable.cleanup()
    assert len(driver.writes) == 1
    sequence = driver.writes[0]
    assert "a=d" in sequence
    assert "d=I" in sequence
    assert "i=42" in sequence
    assert "q=2" in sequence
    assert renderable.terminal_image_id is None


async def test_viewer_close_frees_its_image():
    app = MessengerApp(_EmptyBackend(), demo=True, inline_audio_output="null")
    async with app.run_test(size=(80, 24)) as pilot:
        viewer = _viewer(PILImage.new("RGB", (20, 10)))
        await app.push_screen(viewer)
        await pilot.pause(0.25)
        renderable = viewer._media_widget._renderable
        cleanup = mock.Mock(wraps=renderable.cleanup)
        renderable.cleanup = cleanup
        viewer.action_close()
        await pilot.pause(0.2)
        cleanup.assert_called_once_with()


async def test_all_captured_kitty_deletes_are_id_scoped(monkeypatch):
    import textual_image.renderable.tgp as tgp

    monkeypatch.setattr(ImageWidget, "_Renderable", tgp.Image)
    monkeypatch.setattr(_ViewerImageWidget, "_Renderable", tgp.Image)
    writes: list[str] = []

    def capture_send(*, payload=None, **kwargs):
        fields = ",".join(f"{key}={value}" for key, value in kwargs.items())
        writes.append(f"\x1b_G{fields};{payload or ''}\x1b\\")

    monkeypatch.setattr(tgp, "_send_tgp_message", capture_send)
    app = MessengerApp(_EmptyBackend(), demo=True, inline_audio_output="null")
    async with app.run_test(size=(80, 24)) as pilot:
        original_write = app._driver.write

        def capture_write(value: str) -> None:
            writes.append(value)
            original_write(value)

        monkeypatch.setattr(app._driver, "write", capture_write)
        widget = ImageWidget(PILImage.new("RGB", (40, 20), "navy"))
        widget.styles.width = 10
        widget.styles.height = 5
        await app.screen.mount(widget)
        await pilot.pause(0.2)
        widget.refresh()
        await pilot.pause(0.2)
        await widget.remove()
        await pilot.pause(0.2)

        viewer = _viewer(PILImage.new("RGB", (40, 20), "navy"))
        await app.push_screen(viewer)
        await pilot.pause(0.25)
        viewer.action_close()
        await pilot.pause(0.2)

    commands = []
    for match in re.finditer(r"\x1b_G([^;\x1b]*)(?:;|\x1b)", "".join(writes)):
        commands.append(dict(
            field.split("=", 1) for field in match.group(1).split(",") if "=" in field
        ))
    deletes = [fields for fields in commands if fields.get("a") == "d"]
    transmissions = [fields for fields in commands if fields.get("f") == "100"]
    # The widget and viewer each transmit once. The intermediate widget
    # refresh reuses its ID instead of encoding and transmitting a third one.
    assert len(deletes) == len(transmissions) == 2, (len(writes), commands)
    assert len({fields["i"] for fields in transmissions}) == 2
    assert {fields["i"] for fields in deletes} == {
        fields["i"] for fields in transmissions
    }
    assert all(
        fields.get("d") == "I"
        and fields.get("i", "").isdigit()
        and "I" not in fields
        for fields in deletes
    )
