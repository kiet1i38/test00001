"""Tests for the MediaViewer modal (photo / video / GIF) and its cleanup.

Runs at 125x65, 80x24, 40x14 and 20x8.  Media is generated with ffmpeg
lavfi / PIL only; audio always uses the null output.  Mouse sequences that
depend on Textual's App-level Click generation are injected through
``app.post_message`` (the same path a real driver takes); simpler widget
clicks use the pilot.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest
from PIL import Image as PILImage
from textual import events as tx_events
from textual.app import App, ComposeResult
from textual.widgets import Static

from m_tui.media import MediaError, VideoMetadata, probe_video_metadata
from m_tui.media_viewer import MediaViewer, MediaViewerResult, active_player_count

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None
    or shutil.which("ffprobe") is None
    or shutil.which("mpv") is None,
    reason="ffmpeg/ffprobe/mpv not installed",
)

SIZES = [(125, 65), (80, 24), (40, 14), (20, 8)]
CELL_PX = (10, 20)  # injected cell pixel size for deterministic geometry


# ----------------------------------------------------------------------
# Generated media
# ----------------------------------------------------------------------


def _run_media(args: list[str]) -> None:
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    subprocess.run(args, check=True, capture_output=True, timeout=120, env=env)


@pytest.fixture(scope="module")
def media_files(tmp_path_factory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("viewer-media")
    av = root / "mtui_viewer_test_av.mp4"
    _run_media([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=duration=8:size=320x180:rate=15",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=8",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", str(av),
    ])
    plain = root / "mtui_viewer_test_plain.mp4"
    _run_media([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=duration=12:size=160x120:rate=15",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(plain),
    ])
    tiny = root / "mtui_viewer_test_tiny.mp4"
    _run_media([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=duration=2.5:size=96x64:rate=15",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(tiny),
    ])
    gif = root / "mtui_viewer_test_anim.gif"
    _run_media([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=duration=2:size=64x48:rate=10",
        "-loop", "0", str(gif),
    ])
    return {"av": av, "plain": plain, "tiny": tiny, "gif": gif}


@pytest.fixture(scope="module")
def media_meta(media_files) -> dict[str, VideoMetadata]:
    return {name: probe_video_metadata(path) for name, path in media_files.items()}


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------


def _mouse(cls, x: int, y: int, **kwargs):
    """A mouse event in screen coordinates, as a real driver would send."""
    return cls(
        widget=None,
        x=x,
        y=y,
        delta_x=0,
        delta_y=0,
        button=1,
        shift=False,
        meta=False,
        ctrl=False,
        screen_x=x,
        screen_y=y,
        **kwargs,
    )


async def _tap(app: App, pilot, x: int, y: int) -> None:
    """Press and release at screen (x, y) through the App event path.

    The App generates the Click itself (same widget for down and up), which
    is the production behaviour the viewer must handle.
    """
    app.post_message(_mouse(tx_events.MouseDown, x, y))
    await pilot.pause()
    app.post_message(_mouse(tx_events.MouseUp, x, y))
    await pilot.pause()


async def _until(pilot, predicate, timeout: float = 8.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await pilot.pause(0.05)
            await asyncio.sleep(0.01)


async def _wait_player_gone(pilot, timeout: float = 15.0) -> None:
    await _until(pilot, lambda: active_player_count() == 0, timeout)


def _m_tui_threads() -> list[str]:
    return [t.name for t in threading.enumerate() if t.name.startswith("m-tui")]


def _own_pids() -> set[int]:
    """This process and its ancestors (their cmdlines may quote test source)."""
    pids: set[int] = set()
    pid = os.getpid()
    while pid and pid not in pids:
        pids.add(pid)
        try:
            with open(f"/proc/{pid}/stat", "rb") as handle:
                data = handle.read()
            rest = data.rsplit(b")", 1)[1].split()
            pid = int(rest[1])  # ppid
        except (OSError, IndexError, ValueError):
            break
    return pids


def _leaked_processes(marker: str) -> list[str]:
    leaked = []
    own = _own_pids()
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) in own:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as handle:
                cmd = handle.read().replace(b"\x00", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if marker in cmd:
            leaked.append(cmd)
    return leaked


def _photo(width: int = 400, height: int = 300, color: str = "navy") -> PILImage.Image:
    return PILImage.new("RGB", (width, height), color)


def _instant_loader(image: PILImage.Image):
    async def loader(key: str) -> PILImage.Image:
        return image

    return loader


class _PhotoGroup:
    """Fake photo group: instant step callback, controllable load delays."""

    def __init__(self, specs: list[tuple[str, PILImage.Image, float]]) -> None:
        self.specs = specs
        self.pos = 0

    async def loader(self, key: str) -> PILImage.Image:
        for item_key, image, delay in self.specs:
            if item_key == key:
                if delay:
                    await asyncio.sleep(delay)
                return image
        raise MediaError(f"unknown photo key {key!r}")

    async def step(self, delta: int):
        new = self.pos + delta
        if new < 0 or new >= len(self.specs):
            return None
        self.pos = new
        return self.specs[new][0], f"{new + 1}/{len(self.specs)}"


class _ChatTile(Static):
    """Chat content below the modal; records clicks that reach it."""

    def __init__(self) -> None:
        super().__init__("chat tile", id="chat-tile")
        self.presses = 0
        self.clicks = 0
        self.open_factory = None  # set by tests: async callable opening a viewer

    async def on_mouse_down(self, event) -> None:
        self.presses += 1
        if self.presses == 2 and self.open_factory is not None:
            await self.open_factory()

    def on_click(self, event) -> None:
        self.clicks += 1


class _ViewerApp(App[None]):
    CSS = "_ChatTile { height: 1fr; }"

    def __init__(self) -> None:
        super().__init__()
        self.results: list[MediaViewerResult] = []
        self.tile = _ChatTile()

    def compose(self) -> ComposeResult:
        yield self.tile


def _photo_viewer(group=None, **kwargs) -> MediaViewer:
    kwargs.setdefault("cell_pixel_size", CELL_PX)
    if group is not None:
        kwargs.setdefault("photo_loader", group.loader)
        kwargs.setdefault("on_step", group.step)
        kwargs.setdefault("position_text", "1/3")
    else:
        kwargs.setdefault("photo_loader", _instant_loader(_photo()))
    return MediaViewer(kind="photo", item_key="a", **kwargs)


def _video_viewer(path: Path, meta: VideoMetadata, **kwargs) -> MediaViewer:
    kwargs.setdefault("cell_pixel_size", CELL_PX)
    kwargs.setdefault("audio_output", "null")
    kwargs.setdefault("kitty", False)
    return MediaViewer(
        kind="video", item_key="v", path=path, metadata=meta, **kwargs
    )


def _gif_viewer(path: Path, meta: VideoMetadata, **kwargs) -> MediaViewer:
    kwargs.setdefault("cell_pixel_size", CELL_PX)
    kwargs.setdefault("kitty", False)
    return MediaViewer(kind="gif", item_key="g", path=path, metadata=meta, **kwargs)


def _container(viewer: MediaViewer):
    return viewer.query_one("#viewer-container")


def _outside_point(region, width: int, height: int) -> tuple[int, int]:
    """A screen point just outside the container region."""
    if region.x > 0:
        return region.x - 1, region.y + region.height // 2
    if region.right < width:
        return region.right, region.y + region.height // 2
    if region.y > 0:
        return region.x + region.width // 2, region.y - 1
    return region.x + region.width // 2, region.bottom


# ----------------------------------------------------------------------
# Layout at all four terminal sizes
# ----------------------------------------------------------------------


@pytest.mark.parametrize("size", SIZES)
async def test_photo_layout_fit(size) -> None:
    width, height = size
    app = _ViewerApp()
    async with app.run_test(size=size) as pilot:
        viewer = _photo_viewer()
        await app.push_screen(viewer, app.results.append)
        await pilot.pause(0.2)
        region = _container(viewer).region
        assert region.width > 0 and region.height > 0
        assert region.x >= 0 and region.y >= 0
        assert region.right <= width and region.bottom <= height
        # About 90% of the screen at most.
        assert region.width <= int(width * 0.9) + 1
        assert region.height <= int(height * 0.9) + 1
        if width >= 40 and height >= 14:
            # At least 2 columns and 1 row of chat visible on every side.
            assert region.x >= 2
            assert region.right <= width - 2
            assert region.y >= 1
            assert region.bottom <= height - 1
        # Aspect ratio preserved with the real cell pixel size (10x20):
        # a 400x300 photo has cell aspect (400*20)/(300*10) = 2.667.
        media = viewer._media_widget
        media_region = media.region
        assert media_region.width > 0 and media_region.height > 0
        aspect = media_region.width / media_region.height
        assert abs(aspect - 8 / 3) <= 0.25
        # 2x upscale cap: 400x300 px at most 800x600 px on screen.
        assert media_region.width * CELL_PX[0] <= 2 * 400 + CELL_PX[0]
        assert media_region.height * CELL_PX[1] <= 2 * 300 + CELL_PX[1]
        await pilot.press("escape")
        await pilot.pause(0.1)


@pytest.mark.parametrize("size", SIZES)
async def test_video_layout_fit(size, media_files, media_meta) -> None:
    width, height = size
    app = _ViewerApp()
    async with app.run_test(size=size) as pilot:
        viewer = _video_viewer(media_files["plain"], media_meta["plain"])
        await app.push_screen(viewer, app.results.append)
        await pilot.pause(0.3)
        region = _container(viewer).region
        assert region.width > 0 and region.height > 0
        assert region.x >= 0 and region.y >= 0
        assert region.right <= width and region.bottom <= height
        assert region.width <= int(width * 0.9) + 1
        assert region.height <= int(height * 0.9) + 1
        if width >= 40 and height >= 14:
            assert region.x >= 2
            assert region.right <= width - 2
            assert region.y >= 1
            assert region.bottom <= height - 1
        # Video gets a full-width SeekBar row below the picture.
        assert viewer._seek_bar is not None
        seek_region = viewer._seek_bar.region
        media_region = viewer._media_widget.region
        assert seek_region.y >= media_region.bottom
        # The SeekBar spans the full inner width (never narrower than the
        # picture); a narrower picture is centred inside it.
        assert seek_region.width == viewer._inner_w
        assert seek_region.width >= media_region.width
        left_gap = media_region.x - seek_region.x
        right_gap = seek_region.right - media_region.right
        assert abs(left_gap - right_gap) <= 1
        # 160x120 source, cell 10x20 -> cell aspect (160*20)/(120*10) = 2.667.
        aspect = media_region.width / media_region.height
        assert abs(aspect - 8 / 3) <= 0.3
        await pilot.press("escape")
        await pilot.pause(0.1)
        await _wait_player_gone(pilot)


@pytest.mark.parametrize("size", SIZES)
async def test_gif_layout_no_seekbar(size, media_files, media_meta) -> None:
    width, height = size
    app = _ViewerApp()
    async with app.run_test(size=size) as pilot:
        viewer = _gif_viewer(media_files["gif"], media_meta["gif"])
        await app.push_screen(viewer, app.results.append)
        await pilot.pause(0.25)
        region = _container(viewer).region
        assert region.width > 0 and region.height > 0
        assert region.right <= width and region.bottom <= height
        assert viewer._seek_bar is None
        await pilot.press("escape")
        await pilot.pause(0.1)
        await _wait_player_gone(pilot)


async def test_small_photo_not_upscaled_over_2x() -> None:
    app = _ViewerApp()
    async with app.run_test(size=(125, 65)) as pilot:
        small = _photo(40, 30, "darkred")
        viewer = MediaViewer(
            kind="photo",
            item_key="s",
            photo_loader=_instant_loader(small),
            cell_pixel_size=CELL_PX,
        )
        await app.push_screen(viewer, app.results.append)
        await pilot.pause(0.3)
        media_region = viewer._media_widget.region
        # 40x30 px may grow to at most 80x60 px (2x), i.e. 8x3 cells.
        assert media_region.width * CELL_PX[0] <= 2 * 40 + CELL_PX[0]
        assert media_region.height * CELL_PX[1] <= 2 * 30 + CELL_PX[1]
        assert media_region.width <= 8
        assert media_region.height <= 3
        await pilot.press("escape")
        await pilot.pause(0.2)


# ----------------------------------------------------------------------
# Photo loading, errors, stepping, stale loads
# ----------------------------------------------------------------------


async def test_photo_loading_placeholder_then_image() -> None:
    app = _ViewerApp()

    async def slow_loader(key: str) -> PILImage.Image:
        await asyncio.sleep(0.25)
        return _photo()

    async with app.run_test(size=(80, 24)) as pilot:
        viewer = MediaViewer(
            kind="photo", item_key="a", photo_loader=slow_loader, cell_pixel_size=CELL_PX
        )
        await app.push_screen(viewer, app.results.append)
        await pilot.pause(0.1)
        # Reserved box with a readable loading message while decoding.
        placeholder = viewer.query_one("#viewer-media-placeholder", Static)
        assert "Loading photo" in str(placeholder.content)
        assert placeholder.region.width > 0 and placeholder.region.height > 0
        await _until(pilot, lambda: viewer._media_state == "ready", timeout=3)
        assert viewer._photo_image is not None
        assert viewer._media_widget.__class__.__name__ == "_ViewerImageWidget"
        await pilot.press("escape")
        await pilot.pause(0.2)


async def test_photo_load_error_is_readable() -> None:
    app = _ViewerApp()

    async def failing_loader(key: str) -> PILImage.Image:
        raise MediaError("corrupt file")

    async with app.run_test(size=(80, 24)) as pilot:
        viewer = MediaViewer(
            kind="photo", item_key="a", photo_loader=failing_loader, cell_pixel_size=CELL_PX
        )
        await app.push_screen(viewer, app.results.append)
        await _until(pilot, lambda: viewer._media_state == "error", timeout=3)
        placeholder = viewer.query_one("#viewer-media-placeholder", Static)
        assert "Could not load photo" in str(placeholder.content)
        assert "corrupt file" in str(placeholder.content)
        # Escape still closes and reports the (unchanged) item key.
        await pilot.press("escape")
        await pilot.pause(0.2)
        assert app.results and app.results[0].item_key == "a"


async def test_photo_step_keys_and_wheel() -> None:
    group = _PhotoGroup([
        ("a", _photo(color="navy"), 0.0),
        ("b", _photo(color="darkred"), 0.0),
        ("c", _photo(color="darkgreen"), 0.0),
    ])
    app = _ViewerApp()
    async with app.run_test(size=(80, 24)) as pilot:
        viewer = _photo_viewer(group)
        await app.push_screen(viewer, app.results.append)
        await _until(pilot, lambda: viewer._media_state == "ready", timeout=3)
        assert viewer._item_key == "a"

        await pilot.press("right")
        await _until(pilot, lambda: viewer._item_key == "b", timeout=3)
        assert "2/3" in str(viewer.query_one("#viewer-hint", Static).content)

        # Mouse wheel steps too (scroll down = next).
        app.post_message(_mouse(tx_events.MouseScrollDown, 40, 12))
        await _until(pilot, lambda: viewer._item_key == "c", timeout=3)

        # At the end of the group the step callback returns None: no change.
        await pilot.press("right")
        await pilot.pause(0.2)
        assert viewer._item_key == "c"

        await pilot.press("left")
        await _until(pilot, lambda: viewer._item_key == "b", timeout=3)

        app.post_message(_mouse(tx_events.MouseScrollUp, 40, 12))
        await _until(pilot, lambda: viewer._item_key == "a", timeout=3)

        await pilot.press("left")
        await pilot.pause(0.2)
        assert viewer._item_key == "a"

        await pilot.press("escape")
        await pilot.pause(0.2)
        assert app.results[0].item_key == "a"
        assert app.results[0].kind == "photo"
        assert app.results[0].position == 0.0
        assert app.results[0].was_playing is False


async def test_stale_load_does_not_replace_newer_photo() -> None:
    group = _PhotoGroup([
        ("a", _photo(color="navy"), 0.0),
        ("b", _photo(color="darkred"), 0.35),  # slow load
        ("c", _photo(color="darkgreen"), 0.02),  # fast load
    ])
    app = _ViewerApp()
    async with app.run_test(size=(80, 24)) as pilot:
        viewer = _photo_viewer(group)
        await app.push_screen(viewer, app.results.append)
        await _until(pilot, lambda: viewer._media_state == "ready", timeout=3)

        await pilot.press("right")  # starts the slow load of "b"
        await pilot.pause(0.05)
        await pilot.press("right")  # supersedes it with the fast load of "c"
        await _until(pilot, lambda: viewer._item_key == "c", timeout=3)
        fast_image = viewer._photo_image

        # The slow "b" load finishes later; it must not replace "c".
        await pilot.pause(0.5)
        assert viewer._item_key == "c"
        assert viewer._photo_image is fast_image
        assert viewer._media_widget.image is fast_image
        await pilot.press("escape")
        await pilot.pause(0.2)
        assert app.results[0].item_key == "c"


# ----------------------------------------------------------------------
# Closing: Escape, q, clicks inside/outside, opening-gesture guard
# ----------------------------------------------------------------------


@pytest.mark.parametrize("size", SIZES)
async def test_click_inside_and_outside_border(size) -> None:
    width, height = size
    app = _ViewerApp()
    async with app.run_test(size=size) as pilot:
        viewer = _photo_viewer()
        await app.push_screen(viewer, app.results.append)
        await pilot.pause(0.2)
        region = _container(viewer).region

        # Just inside the border (on the border cell itself): stays open.
        await _tap(app, pilot, region.x, region.y + region.height // 2)
        await pilot.pause(0.05)
        assert app.screen is viewer
        assert app.results == []

        # Inside on the hint line: stays open.
        hint = viewer.query_one("#viewer-hint", Static)
        await _tap(app, pilot, hint.region.x + 1, hint.region.y)
        await pilot.pause(0.05)
        assert app.screen is viewer

        # Just outside the border: closes, and the click never reaches chat.
        ox, oy = _outside_point(region, width, height)
        await _tap(app, pilot, ox, oy)
        await pilot.pause(0.15)
        assert app.screen is not viewer
        assert len(app.results) == 1
        assert app.tile.clicks == 0


@pytest.mark.parametrize("size", SIZES)
async def test_escape_and_q_close(size) -> None:
    app = _ViewerApp()
    async with app.run_test(size=size) as pilot:
        viewer = _photo_viewer()
        await app.push_screen(viewer, app.results.append)
        await pilot.pause(0.2)
        await pilot.press("escape")
        await pilot.pause(0.15)
        assert app.screen is not viewer
        assert len(app.results) == 1

        viewer2 = _photo_viewer()
        await app.push_screen(viewer2, app.results.append)
        await pilot.pause(0.2)
        await pilot.press("q")
        await pilot.pause(0.15)
        assert app.screen is not viewer2
        assert len(app.results) == 2


@pytest.mark.parametrize("size", SIZES)
async def test_double_click_opening_sequence(size) -> None:
    """The press that opened the viewer must not close it, even when its
    release/Click events arrive after the screen opened."""
    width, height = size
    app = _ViewerApp()
    async with app.run_test(size=size) as pilot:
        holder: dict[str, MediaViewer] = {}

        async def open_viewer() -> None:
            viewer = _photo_viewer()
            holder["viewer"] = viewer
            await app.push_screen(viewer, app.results.append)

        app.tile.open_factory = open_viewer
        x, y = width // 2, height // 2

        # First click of the double click: selects the tile only.
        await _tap(app, pilot, x, y)
        assert app.tile.presses == 1
        assert app.tile.clicks == 1

        # Second press opens the viewer (worst case: on MouseDown, so the
        # release and Click arrive after the screen opened).
        app.post_message(_mouse(tx_events.MouseDown, x, y))
        await pilot.pause(0.25)
        viewer = holder["viewer"]
        assert app.screen is viewer

        # The straddling release arrives at the modal: swallowed.
        app.post_message(_mouse(tx_events.MouseUp, x, y))
        await pilot.pause(0.05)
        assert app.screen is viewer
        assert app.results == []

        # A straddling Click (chain=2) as older Textual versions could
        # generate: also swallowed, and it does not reach the chat.
        app.post_message(_mouse(tx_events.Click, x, y, chain=2))
        await pilot.pause(0.05)
        assert app.screen is viewer
        assert app.results == []
        assert app.tile.clicks == 1

        # A genuine click outside the window closes it.
        region = _container(viewer).region
        ox, oy = _outside_point(region, width, height)
        await _tap(app, pilot, ox, oy)
        await pilot.pause(0.15)
        assert app.screen is not viewer
        assert len(app.results) == 1
        # The closing click did not reach the chat below either.
        assert app.tile.clicks == 1


async def test_opening_click_does_not_toggle_pause(media_files, media_meta) -> None:
    """A straddling Click landing on the picture must not toggle pause."""
    app = _ViewerApp()
    async with app.run_test(size=(80, 24)) as pilot:
        holder: dict[str, MediaViewer] = {}

        async def open_viewer() -> None:
            viewer = _video_viewer(media_files["plain"], media_meta["plain"])
            holder["viewer"] = viewer
            await app.push_screen(viewer, app.results.append)

        app.tile.open_factory = open_viewer
        x, y = 40, 12  # screen centre: over the tile, later over the picture

        await _tap(app, pilot, x, y)
        app.post_message(_mouse(tx_events.MouseDown, x, y))
        await pilot.pause(0.4)
        viewer = holder["viewer"]
        player = viewer._player
        assert player is not None and not player.paused

        # Straddling release + Click land on the picture: no pause toggle.
        app.post_message(_mouse(tx_events.MouseUp, x, y))
        await pilot.pause(0.1)
        app.post_message(_mouse(tx_events.Click, x, y, chain=2))
        await pilot.pause(0.1)
        assert app.screen is viewer
        assert not player.paused

        # A genuine click on the picture toggles pause.
        await pilot.click(viewer._media_widget)
        await pilot.pause(0.2)
        assert player.paused

        await pilot.press("escape")
        await pilot.pause(0.2)
        await _wait_player_gone(pilot)


# ----------------------------------------------------------------------
# Video interactions
# ----------------------------------------------------------------------


async def test_video_space_and_click_toggle_pause(media_files, media_meta) -> None:
    app = _ViewerApp()
    async with app.run_test(size=(80, 24)) as pilot:
        viewer = _video_viewer(media_files["plain"], media_meta["plain"])
        await app.push_screen(viewer, app.results.append)
        player = viewer._player
        await _until(pilot, lambda: player.position() > 0.3, timeout=6)

        await pilot.press("space")
        await pilot.pause(0.15)
        assert player.paused
        frozen = player.position()
        await pilot.pause(0.3)
        assert abs(player.position() - frozen) < 0.05

        # Clicking the picture resumes.
        await pilot.click(viewer._media_widget)
        await pilot.pause(0.3)
        assert not player.paused
        assert player.position() > frozen

        await pilot.press("space")
        await pilot.pause(0.15)
        assert player.paused

        await pilot.press("escape")
        await pilot.pause(0.2)
        assert app.results[0].was_playing is False
        await _wait_player_gone(pilot)


async def test_video_left_right_seek_5s(media_files, media_meta) -> None:
    app = _ViewerApp()
    async with app.run_test(size=(80, 24)) as pilot:
        viewer = _video_viewer(
            media_files["plain"], media_meta["plain"], start_position=1.0
        )
        await app.push_screen(viewer, app.results.append)
        player = viewer._player
        await pilot.pause(0.4)
        await pilot.press("space")  # pause for a deterministic position
        await pilot.pause(0.15)
        assert player.paused
        base = player.position()

        await pilot.press("right")
        await pilot.pause(0.15)
        assert abs(player.position() - (base + 5.0)) <= 0.01
        assert player.paused  # pause state survives the seek

        await pilot.press("left")
        await pilot.pause(0.15)
        assert abs(player.position() - base) <= 0.01

        await pilot.press("escape")
        await pilot.pause(0.2)
        await _wait_player_gone(pilot)


async def test_video_seekbar_press_and_drag_seeks(media_files, media_meta) -> None:
    app = _ViewerApp()
    async with app.run_test(size=(80, 24)) as pilot:
        viewer = _video_viewer(media_files["plain"], media_meta["plain"])
        await app.push_screen(viewer, app.results.append)
        player = viewer._player
        await pilot.pause(0.4)
        await pilot.press("space")
        await pilot.pause(0.15)
        bar = viewer._seek_bar
        assert bar is not None
        width = bar.size.width or viewer._media_cells[0]
        bar_start, bar_w, _ = bar._compute_layout(width)
        assert bar_w > 0

        x1 = bar_start + bar_w // 4
        x2 = bar_start + (3 * bar_w) // 4
        await pilot.mouse_down(bar, offset=(x1, 0))
        await pilot.pause(0.05)
        assert bar.dragging
        await pilot.hover(bar, offset=(x2, 0))
        await pilot.pause(0.2)
        await pilot.mouse_up(bar, offset=(x2, 0))
        await pilot.pause(0.2)
        assert not bar.dragging

        expected = bar._position_for_x(x2)
        assert abs(player.position() - expected) <= 0.01
        await pilot.press("escape")
        await pilot.pause(0.2)
        await _wait_player_gone(pilot)


async def test_video_escape_during_drag_cancels_only_drag(media_files, media_meta) -> None:
    app = _ViewerApp()
    async with app.run_test(size=(80, 24)) as pilot:
        viewer = _video_viewer(media_files["plain"], media_meta["plain"])
        await app.push_screen(viewer, app.results.append)
        await pilot.pause(0.4)
        bar = viewer._seek_bar
        width = bar.size.width or viewer._media_cells[0]
        bar_start, bar_w, _ = bar._compute_layout(width)

        await pilot.mouse_down(bar, offset=(bar_start + bar_w // 2, 0))
        await pilot.pause(0.05)
        assert bar.dragging

        await pilot.press("escape")
        await pilot.pause(0.15)
        # Escape during a drag cancels only the drag; the viewer stays open.
        assert not bar.dragging
        assert app.screen is viewer
        assert app.results == []

        await pilot.press("escape")
        await pilot.pause(0.2)
        assert app.screen is not viewer
        assert len(app.results) == 1
        await _wait_player_gone(pilot)


async def test_video_end_holds_last_frame_and_space_replays(media_files, media_meta) -> None:
    app = _ViewerApp()
    async with app.run_test(size=(80, 24)) as pilot:
        duration = media_meta["tiny"].duration
        # Start near the end so the end-of-video path is reached quickly.
        viewer = _video_viewer(
            media_files["tiny"], media_meta["tiny"], start_position=duration - 0.6
        )
        await app.push_screen(viewer, app.results.append)
        player = viewer._player
        await _until(pilot, lambda: player.ended, timeout=10)
        # Stopped on the last frame, not torn down.
        assert abs(player.position() - duration) <= 0.05
        assert player.paused
        assert player.widget.frame is not None
        assert viewer._media_widget is player.widget

        # Space replays from 0 with a fresh player.
        await pilot.press("space")
        await pilot.pause(0.2)
        new_player = viewer._player
        assert new_player is not player
        await _until(pilot, lambda: new_player.position() > 0.05, timeout=6)
        assert not new_player.ended

        await pilot.press("escape")
        await pilot.pause(0.2)
        await _wait_player_gone(pilot)


async def test_video_with_audio_plays_and_reports_playing(media_files, media_meta) -> None:
    app = _ViewerApp()
    async with app.run_test(size=(80, 24)) as pilot:
        viewer = _video_viewer(media_files["av"], media_meta["av"])
        await app.push_screen(viewer, app.results.append)
        player = viewer._player
        await _until(pilot, lambda: player.position() > 0.5, timeout=10)
        assert player.audio is not None  # mpv audio clock with null output
        assert not player.paused

        await pilot.press("escape")
        await pilot.pause(0.2)
        result = app.results[0]
        assert result.kind == "video"
        assert result.was_playing is True
        assert result.position > 0.3
        await _wait_player_gone(pilot)


@pytest.mark.parametrize("size", [(80, 24), (20, 8)])
async def test_gif_loops_silently_no_seek(size, media_files, media_meta) -> None:
    app = _ViewerApp()
    async with app.run_test(size=size) as pilot:
        viewer = _gif_viewer(media_files["gif"], media_meta["gif"])
        await app.push_screen(viewer, app.results.append)
        player = viewer._player
        await pilot.pause(0.5)
        assert viewer._seek_bar is None
        assert player.loop
        assert not player.seekable

        first = player.position()
        await pilot.pause(0.4)
        assert player.position() != first  # looping playback advances

        # Seeking keys do nothing for a GIF.
        await pilot.press("right")
        await pilot.press("left")
        await pilot.pause(0.2)
        assert app.screen is viewer

        await pilot.press("escape")
        await pilot.pause(0.2)
        result = app.results[0]
        assert result.kind == "gif"
        assert result.was_playing is True
        await _wait_player_gone(pilot)


# ----------------------------------------------------------------------
# Resize, seek+close position, cleanup
# ----------------------------------------------------------------------


async def test_resize_during_video_keeps_position_and_pause(media_files, media_meta) -> None:
    app = _ViewerApp()
    async with app.run_test(size=(80, 24)) as pilot:
        viewer = _video_viewer(media_files["plain"], media_meta["plain"])
        await app.push_screen(viewer, app.results.append)
        player = viewer._player
        await _until(pilot, lambda: player.position() > 0.3, timeout=6)
        await pilot.press("space")
        await pilot.pause(0.15)
        assert player.paused
        paused_at = player.position()
        cells_before = viewer._media_cells
        old_player = player

        await pilot.resize_terminal(125, 65)
        await pilot.pause(0.65)  # debounce + player restart
        assert viewer._media_cells != cells_before
        assert viewer._media_cells[0] > cells_before[0]
        new_player = viewer._player
        assert new_player is not old_player
        assert new_player.paused
        assert abs(new_player.position() - paused_at) <= 0.5

        await pilot.resize_terminal(40, 14)
        await pilot.pause(0.65)
        assert viewer._media_cells[0] < cells_before[0]
        assert abs(viewer._player.position() - paused_at) <= 0.5
        assert viewer._player.paused

        await pilot.press("escape")
        await pilot.pause(0.2)
        result = app.results[0]
        assert abs(result.position - paused_at) <= 0.5
        assert result.was_playing is False
        await _wait_player_gone(pilot)


async def test_seek_and_close_returns_position(media_files, media_meta) -> None:
    app = _ViewerApp()
    async with app.run_test(size=(80, 24)) as pilot:
        # Paused seek via the SeekBar is exact.
        viewer = _video_viewer(
            media_files["plain"], media_meta["plain"], start_position=2.0
        )
        await app.push_screen(viewer, app.results.append)
        player = viewer._player
        await pilot.pause(0.4)
        await pilot.press("space")
        await pilot.pause(0.15)
        bar = viewer._seek_bar
        width = bar.size.width or viewer._media_cells[0]
        bar_start, bar_w, _ = bar._compute_layout(width)
        mid_x = bar_start + bar_w // 2
        expected = bar._position_for_x(mid_x)

        await pilot.click(bar, offset=(mid_x, 0))
        await pilot.pause(0.2)
        assert abs(player.position() - expected) <= 0.01

        await pilot.press("escape")
        await pilot.pause(0.2)
        assert abs(app.results[0].position - expected) <= 0.01
        await _wait_player_gone(pilot)

        # Seek while playing, then close: position within 0.5 s.
        viewer2 = _video_viewer(media_files["plain"], media_meta["plain"])
        await app.push_screen(viewer2, app.results.append)
        player2 = viewer2._player
        await _until(pilot, lambda: player2.position() > 0.5, timeout=6)
        await pilot.press("right")
        await pilot.pause(0.05)
        after_seek = player2.position()
        await pilot.press("escape")
        await pilot.pause(0.2)
        result = app.results[1]
        assert abs(result.position - after_seek) <= 0.5
        assert result.was_playing is True
        await _wait_player_gone(pilot)


async def test_rapid_open_close_20_leaves_no_processes(media_files, media_meta) -> None:
    marker = "mtui_viewer_test"
    app = _ViewerApp()
    audio_clocks = []
    async with app.run_test(size=(80, 24)) as pilot:
        for _ in range(20):
            viewer = _video_viewer(media_files["av"], media_meta["av"])
            await app.push_screen(viewer, app.results.append)
            await pilot.pause(0.05)
            player = viewer._player
            if player is not None and player.audio is not None:
                audio_clocks.append(player.audio)
            await pilot.press("escape")
            await pilot.pause(0.05)
        assert len(app.results) == 20

        await _wait_player_gone(pilot, timeout=20)
        await _until(pilot, lambda: not _m_tui_threads(), timeout=10)
        assert active_player_count() == 0
        assert _m_tui_threads() == []
        # Both ffmpeg and mpv carry the media path in their cmdline.
        assert _leaked_processes(marker) == []
        # Every temp socket directory of our own audio clocks is gone.
        assert len(audio_clocks) == 20
        for clock in audio_clocks:
            assert clock.directory is None or not clock.directory.exists()


async def _until_static(predicate, timeout: float = 10.0) -> None:
    """Poll without a pilot (used after the app has shut down)."""
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.05)


async def test_app_exit_with_viewer_open_cleans_up(media_files, media_meta) -> None:
    """App shutdown with the viewer still open leaves no player, thread or
    child process behind (on_unmount plus the atexit backstop)."""
    marker = "mtui_viewer_test"
    app = _ViewerApp()
    async with app.run_test(size=(80, 24)) as pilot:
        viewer = _video_viewer(media_files["av"], media_meta["av"])
        await app.push_screen(viewer, app.results.append)
        await pilot.pause(0.5)
        assert active_player_count() == 1
    # The run_test context exit shuts the app down with the modal open.
    await _until_static(lambda: active_player_count() == 0, timeout=10)
    await _until_static(lambda: not _m_tui_threads(), timeout=10)
    assert _m_tui_threads() == []
    assert _leaked_processes(marker) == []


async def test_kitty_images_deleted_on_close(media_files, media_meta) -> None:
    app = _ViewerApp()
    async with app.run_test(size=(80, 24)) as pilot:
        viewer = _video_viewer(media_files["plain"], media_meta["plain"], kitty=True)
        await app.push_screen(viewer, app.results.append)
        player = viewer._player
        await _until(pilot, lambda: player.widget.frames_displayed > 0, timeout=6)
        widget = player.widget
        assert widget.allocated_image_ids  # Kitty ids were transmitted
        await pilot.press("escape")
        await pilot.pause(0.2)
        # Every transmitted id was deleted; nothing is left in the terminal.
        assert widget._cleaned
        assert widget.allocated_image_ids == frozenset()
        await _wait_player_gone(pilot)


async def test_stop_ui_phase_blocks_under_50ms(media_files, media_meta) -> None:
    """The UI-thread phase of player shutdown (timers, Kitty deletes, kill
    signals) must not block the UI thread; the joining happens off-thread."""
    app = _ViewerApp()
    async with app.run_test(size=(80, 24)) as pilot:
        viewer = _video_viewer(media_files["av"], media_meta["av"])
        await app.push_screen(viewer, app.results.append)
        player = viewer._player
        await pilot.pause(0.6)
        assert player.audio is not None and player.reader is not None

        started = time.monotonic()
        player.stop_ui()
        elapsed = time.monotonic() - started
        assert elapsed < 0.05, f"stop_ui blocked the UI thread for {elapsed:.3f}s"

        # Finish teardown the way the viewer does (off-thread blocking phase).
        viewer._player = None
        viewer._stop_player_offthread(player)
        await _wait_player_gone(pilot)
        await pilot.press("escape")
        await pilot.pause(0.1)


# ----------------------------------------------------------------------
# Review round 2: presentation-clock and window-geometry regressions
# ----------------------------------------------------------------------


async def test_paused_seek_quick_resume_runs_from_target_no_audio(
    media_files, media_meta
) -> None:
    """Seek while paused, then resume inside the 0.1 s settle window (before
    any preview frame arrived): playback must run from the target with frames
    flowing — not fall back to the pre-pause position."""
    app = _ViewerApp()
    async with app.run_test(size=(80, 24)) as pilot:
        viewer = _video_viewer(
            media_files["plain"], media_meta["plain"], start_position=1.0
        )
        await app.push_screen(viewer, app.results.append)
        player = viewer._player
        await _until(pilot, lambda: player.position() > 0.3, timeout=8)
        await pilot.press("space")
        await pilot.pause(0.1)
        assert player.paused
        base = player.position()

        # Back-to-back calls: resume lands within the settle window and
        # before the seek preview frame could arrive.
        player.seek_to(base + 5.0)
        player.resume()
        assert not player.paused

        # The clock must sit at the target immediately after resume; the old
        # code fell back to the pre-pause position and only caught up in real
        # time (frames from the target were held back as "future" meanwhile).
        await pilot.pause(0.3)
        assert player.position() >= base + 4.8
        shown = player.widget.frames_displayed
        await _until(pilot, lambda: player.widget.frames_displayed > shown, timeout=8)
        frame = player.widget.frame
        assert frame is not None
        assert frame.position >= base + 4.5  # frames flow from the target

        await pilot.press("escape")
        await pilot.pause(0.2)
        await _wait_player_gone(pilot)


async def test_resize_while_paused_then_resume_advances(media_files, media_meta) -> None:
    """A player restarted by a resize while paused starts with
    start_paused=True; resuming it must advance the clock from the paused
    position (previously the clock stayed frozen at start_position)."""
    app = _ViewerApp()
    async with app.run_test(size=(80, 24)) as pilot:
        viewer = _video_viewer(
            media_files["plain"], media_meta["plain"], start_position=2.0
        )
        await app.push_screen(viewer, app.results.append)
        player = viewer._player
        await _until(pilot, lambda: player.position() > 0.3, timeout=8)
        await pilot.press("space")
        await pilot.pause(0.15)
        assert player.paused
        paused_at = player.position()
        old_player = player

        await pilot.resize_terminal(125, 65)
        await pilot.pause(0.65)  # debounce + player restart
        new_player = viewer._player
        assert new_player is not old_player
        assert new_player.paused
        assert abs(new_player.position() - paused_at) <= 0.5

        # Resume after the resize: the position must advance past paused_at.
        await pilot.press("space")
        await _until(
            pilot, lambda: viewer._player.position() > paused_at + 0.3, timeout=8
        )
        assert not viewer._player.paused

        await pilot.press("escape")
        await pilot.pause(0.2)
        await _wait_player_gone(pilot)


async def test_audio_error_mid_playback_continues_silently(media_files, media_meta) -> None:
    """When the audio IPC dies mid-playback (error + ended, the signature
    AudioClock._run sets), the video must keep running silently from about
    the last audio position — not jump to the end — and the orphaned mpv
    must be reaped."""
    app = _ViewerApp()
    async with app.run_test(size=(80, 24)) as pilot:
        viewer = _video_viewer(media_files["av"], media_meta["av"])
        await app.push_screen(viewer, app.results.append)
        player = viewer._player
        await _until(pilot, lambda: player.position() > 0.5, timeout=10)
        audio = player.audio
        assert audio is not None
        error_at = player.position()

        # Synthetic IPC death, matching AudioClock._run's failure signature.
        with audio._lock:
            audio._error = "synthetic ipc failure"
            audio._ended = True

        # Playback continues from about the error position.
        await _until(pilot, lambda: player.position() > error_at + 0.3, timeout=8)
        await _until(pilot, lambda: player.audio is None, timeout=8)  # retired
        assert not player.ended
        assert player.position() < media_meta["av"].duration  # no jump to end
        shown = player.widget.frames_displayed
        await _until(pilot, lambda: player.widget.frames_displayed > shown, timeout=8)
        # The orphaned mpv process is reaped by the off-thread retire task.
        await _until(
            pilot,
            lambda: audio.process is not None and audio.process.poll() is not None,
            timeout=8,
        )

        await pilot.press("escape")
        await pilot.pause(0.2)
        await _wait_player_gone(pilot)


async def test_seekbar_drag_release_outside_window_seeks_and_stays_open(
    media_files, media_meta
) -> None:
    """Press on the SeekBar, drag, and release outside the window: the final
    seek is performed (mouse capture delivers the release to the bar) and the
    viewer does not close — no Click is generated because the release widget
    differs from the press widget."""
    app = _ViewerApp()
    async with app.run_test(size=(80, 24)) as pilot:
        viewer = _video_viewer(
            media_files["plain"], media_meta["plain"], start_position=2.0
        )
        await app.push_screen(viewer, app.results.append)
        player = viewer._player
        await _until(pilot, lambda: player.position() > 0.3, timeout=8)
        await pilot.press("space")
        await pilot.pause(0.15)
        assert player.paused

        # A genuine press inside the window (hint line) clears the
        # opening-gesture guard without closing; the container stops the Click.
        hint = viewer.query_one("#viewer-hint", Static)
        await _tap(app, pilot, hint.region.x + 1, hint.region.y)
        await pilot.pause(0.05)
        assert app.screen is viewer

        bar = viewer._seek_bar
        assert bar is not None
        width = bar.size.width or viewer._inner_w
        bar_start, bar_w, _ = bar._compute_layout(width)
        assert bar_w > 0
        bar_x = bar.region.x  # absolute screen column of the bar's left edge
        bar_y = bar.region.y
        x1 = bar_start + bar_w // 4
        x2 = bar_start + (3 * bar_w) // 4

        # Press on the bar through the App event path (production route).
        app.post_message(_mouse(tx_events.MouseDown, bar_x + x1, bar_y))
        await pilot.pause(0.05)
        assert bar.dragging

        # Drag towards 75% of the bar.
        app.post_message(_mouse(tx_events.MouseMove, bar_x + x2, bar_y))
        await pilot.pause(0.05)
        assert bar.dragging

        # Release outside the window (top-left corner, on the dimmed chat).
        app.post_message(_mouse(tx_events.MouseUp, 0, 0))
        await pilot.pause(0.15)

        assert not bar.dragging
        # The final seek was performed with the release column clamped into
        # the bar range (near 0), not left at the drag position (~75%).
        assert player.position() < 1.0
        # The viewer did not close and nothing was dismissed.
        assert app.screen is viewer
        assert app.results == []

        # Control: a genuine outside click now closes the viewer (the guard
        # was cleared above), proving the drag release genuinely produced no
        # closing Click.
        await _tap(app, pilot, 0, 0)
        await pilot.pause(0.15)
        assert app.screen is not viewer
        assert len(app.results) == 1
        await _wait_player_gone(pilot)


async def test_portrait_media_min_inner_width_centred_click_beside() -> None:
    """A portrait photo in a short terminal keeps a readable window: inner
    width floored at min(48, available), picture centred inside it, and a
    click on the empty area beside the picture counts as inside."""
    app = _ViewerApp()
    async with app.run_test(size=(80, 24)) as pilot:
        portrait = _photo(200, 400, "navy")
        group = _PhotoGroup(
            [("a", portrait, 0.0), ("b", _photo(), 0.0), ("c", _photo(), 0.0)]
        )
        viewer = _photo_viewer(group)
        await app.push_screen(viewer, app.results.append)
        await _until(pilot, lambda: viewer._media_state == "ready", timeout=5)
        await pilot.pause(0.1)

        media_region = viewer._media_widget.region
        hint = viewer.query_one("#viewer-hint", Static)
        hint_region = hint.region

        # Inner width floor: min(48, available=68) = 48, not the 18 columns
        # the portrait picture itself needs.
        assert viewer._inner_w == 48
        assert hint_region.width == 48
        # The picture keeps its aspect and is narrower than the inner width.
        assert media_region.width < 48
        # ...and centred inside it.
        media_cx = media_region.x + media_region.width / 2
        hint_cx = hint_region.x + hint_region.width / 2
        assert abs(media_cx - hint_cx) <= 1
        # The hint is not truncated to a few letters.
        assert str(hint.content) == "1/3 | Left/Right/wheel step | Esc closes"

        # Click on the empty area beside the picture (inside the window):
        # stays open.
        beside_x = hint_region.x + 1
        beside_y = media_region.y + media_region.height // 2
        assert not (media_region.x <= beside_x < media_region.right)
        await _tap(app, pilot, beside_x, beside_y)
        await pilot.pause(0.05)
        assert app.screen is viewer
        assert app.results == []

        await pilot.press("escape")
        await pilot.pause(0.15)
        assert len(app.results) == 1
