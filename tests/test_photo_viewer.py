"""Regression tests for full-size photos and kitty image deletion."""

from __future__ import annotations

import re
from types import SimpleNamespace
from unittest import mock

import pytest
from PIL import Image as PILImage

from m_tui.app import (
    ImageWidget,
    MessengerApp,
    PhotoViewer,
    _install_safe_tgp_cleanup,
)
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


@pytest.mark.parametrize("window", [(80, 24), (125, 65)])
@pytest.mark.parametrize("dimensions", [(1200, 2670), (2670, 1200)])
async def test_photo_viewer_fits_popup_within_70_percent(window, dimensions):
    app = MessengerApp(_EmptyBackend(), demo=True, inline_audio_output="null")
    async with app.run_test(size=window) as pilot:
        await pilot.pause(0.1)
        viewer = PhotoViewer(PILImage.new("RGB", dimensions, "navy"))
        await app.push_screen(viewer)
        await pilot.pause(0.25)
        region = viewer.query_one("#photo-full").region
        popup = viewer.query_one("#photo-container").region
        assert region.width > 0 and region.height > 0
        assert region.width <= window[0] * 0.7 + 1
        assert region.height <= window[1] * 0.7 + 1
        assert popup.x >= 0 and popup.y >= 0
        assert popup.right <= window[0] and popup.bottom <= window[1]


@pytest.mark.parametrize("window", [(80, 24), (125, 65)])
async def test_photo_viewer_does_not_enlarge_small_photo(window):
    from textual_image._terminal import get_cell_size

    app = MessengerApp(_EmptyBackend(), demo=True, inline_audio_output="null")
    async with app.run_test(size=window) as pilot:
        await pilot.pause(0.1)
        viewer = PhotoViewer(PILImage.new("RGB", (64, 48), "navy"))
        await app.push_screen(viewer)
        await pilot.pause(0.25)
        region = viewer.query_one("#photo-full").region
        cell = get_cell_size()
        assert region.width <= max(1, round(64 / cell.width))
        assert region.height <= max(1, round(48 / cell.height))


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


def test_viewer_close_frees_its_image():
    viewer = PhotoViewer(PILImage.new("RGB", (20, 10)))
    renderable = mock.Mock()
    viewer._image_widget = SimpleNamespace(_renderable=renderable)
    with mock.patch.object(viewer, "dismiss") as dismiss:
        viewer.action_close()
    renderable.cleanup.assert_called_once_with()
    dismiss.assert_called_once_with(None)


async def test_all_captured_kitty_deletes_are_id_scoped(monkeypatch):
    import textual_image.renderable.tgp as tgp

    monkeypatch.setattr(ImageWidget, "_Renderable", tgp.Image)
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

        viewer = PhotoViewer(PILImage.new("RGB", (40, 20), "navy"))
        await app.push_screen(viewer)
        await pilot.pause(0.2)
        viewer.action_close()
        await pilot.pause(0.2)

    commands = []
    for match in re.finditer(r"\x1b_G([^;\x1b]*)(?:;|\x1b)", "".join(writes)):
        commands.append(dict(
            field.split("=", 1) for field in match.group(1).split(",") if "=" in field
        ))
    deletes = [fields for fields in commands if fields.get("a") == "d"]
    assert len(deletes) >= 3, (len(writes), commands)
    assert all(
        fields.get("d") == "I"
        and fields.get("i", "").isdigit()
        and "I" not in fields
        for fields in deletes
    )
