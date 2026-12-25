"""Off-UI-thread image scaling, encoding, and renderer segment preparation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterator

from PIL import Image as PILImage
from rich.console import Console, ConsoleOptions, RenderResult
from rich.measure import Measurement
from rich.segment import Segment

from textual_image._geometry import ImageSize
from textual_image._pixeldata import PixelData
from textual_image._terminal import get_cell_size, prepare_terminal_sequence
from textual_image.renderable.tgp import Image as _TGPRenderable


@dataclass(frozen=True, slots=True)
class PreparedImage:
    """Renderer-specific output for one image in one reserved cell box."""

    reserved_cell_size: tuple[int, int]
    cell_size: tuple[int, int]
    pixel_size: tuple[int, int]
    tgp_sequence: str | None = None
    image_id: int | None = None
    segments: tuple[Segment, ...] | None = None

    @property
    def is_tgp(self) -> bool:
        return self.tgp_sequence is not None


class PreparedSegmentRenderable:
    """Re-emit segments whose scaling/encoding already ran off the UI thread."""

    def __init__(self, segments: tuple[Segment, ...], cell_size: tuple[int, int]) -> None:
        self._segments = segments
        self._cell_size = cell_size

    def cleanup(self) -> None:
        pass

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        yield from self._segments

    def __rich_measure__(
        self, console: Console, options: ConsoleOptions
    ) -> Measurement:
        width = self._cell_size[0]
        return Measurement(width, width)


class PreparedTGPRenderable(_TGPRenderable):
    """A textual-image TGP renderable whose payload was already transmitted.

    textual-image's virtual Unicode placements can move with their widget:
    rendering the same diacritics needs no new payload. Both transmission
    methods are guarded so a future render can never encode on the UI thread.
    """

    def __init__(
        self,
        image_id: int,
        pixel_size: tuple[int, int],
        cell_size: tuple[int, int],
    ) -> None:
        self._image_data = None  # type: ignore[assignment]
        self._render_size = ImageSize(
            pixel_size[0],
            pixel_size[1],
            cell_size[0],
            cell_size[1],
        )
        self.terminal_image_id: int | None = image_id

    def _send_image_to_terminal(self, width: int, height: int) -> None:
        raise RuntimeError("prepared TGP payload was not transmitted")

    def _create_virtual_placement(self, width: int, height: int) -> None:
        raise RuntimeError("prepared TGP placement was not transmitted")


def is_tgp_renderable(renderable_type: type) -> bool:
    try:
        return issubclass(renderable_type, _TGPRenderable)
    except TypeError:
        return False


def prepare_image_renderable(
    image: PILImage.Image,
    reserved_cell_size: tuple[int, int],
    renderable_type: type,
    *,
    image_id: int | None = None,
) -> PreparedImage:
    """Scale/encode one image and consume its renderer off the UI thread."""
    reserved_w, reserved_h = (
        max(1, int(reserved_cell_size[0])),
        max(1, int(reserved_cell_size[1])),
    )
    if image.width <= 0 or image.height <= 0:
        raise ValueError("cannot render an empty image")
    terminal = get_cell_size()
    cell_w, cell_h = ImageSize(
        image.width,
        image.height,
        width="auto",
        height="auto",
    ).get_cell_size(reserved_w, reserved_h, terminal)
    cell_w = max(1, min(reserved_w, cell_w))
    cell_h = max(1, min(reserved_h, cell_h))
    pixel_size = (cell_w * max(1, terminal.width), cell_h * max(1, terminal.height))
    if is_tgp_renderable(renderable_type):
        if image_id is None:
            image_id = allocate_tgp_image_id()
        payload = PixelData(image).scaled(*pixel_size).to_base64()
        sequence = build_tgp_upload_sequence(image_id, payload, (cell_w, cell_h))
        return PreparedImage(
            reserved_cell_size=(reserved_w, reserved_h),
            cell_size=(cell_w, cell_h),
            pixel_size=pixel_size,
            tgp_sequence=sequence,
            image_id=image_id,
        )

    renderable = renderable_type(image, "auto", "auto")
    try:
        console = Console(
            width=reserved_w,
            height=reserved_h,
            force_terminal=True,
            color_system="truecolor",
            legacy_windows=False,
        )
        options = console.options.update(width=reserved_w, height=reserved_h)
        segments = tuple(console.render(renderable, options=options))
    finally:
        cleanup = getattr(renderable, "cleanup", None)
        if cleanup is not None:
            cleanup()
    return PreparedImage(
        reserved_cell_size=(reserved_w, reserved_h),
        cell_size=(cell_w, cell_h),
        pixel_size=pixel_size,
        segments=segments,
    )


def allocate_tgp_image_id() -> int:
    """Allocate on the UI thread using textual-image's existing ID space."""
    return next(_TGPRenderable._image_id_counter)


def tgp_payload_sequence(image_id: int, chunk: str, *, more: bool) -> str:
    return prepare_terminal_sequence(
        f"\x1b_Gi={image_id},m={1 if more else 0},f=100,q=2;{chunk}\x1b\\"
    )


def tgp_placement_sequence(
    image_id: int, cell_size: tuple[int, int]
) -> str:
    return prepare_terminal_sequence(
        f"\x1b_Ga=p,i={image_id},c={cell_size[0]},r={cell_size[1]},U=1,q=2\x1b\\"
    )


def build_tgp_upload_sequence(
    image_id: int, payload: str, cell_size: tuple[int, int]
) -> str:
    """Build one complete upload so no other graphics command can interleave."""
    chunks = [
        tgp_payload_sequence(
            image_id,
            payload[offset:offset + 4096],
            more=offset + 4096 < len(payload),
        )
        for offset in range(0, len(payload), 4096)
    ]
    chunks.append(tgp_placement_sequence(image_id, cell_size))
    return "".join(chunks)
