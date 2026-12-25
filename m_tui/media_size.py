"""Shared cell-box sizing for loaded and not-yet-loaded inline media."""

from __future__ import annotations

from textual_image._geometry import ImageSize
from textual_image._terminal import CellSize, get_cell_size

SINGLE_MEDIA_MAX_HEIGHT = 16
# A large 4:3 source gives the same box as a typical landscape photo without
# triggering the album tile's no-upscale rule. Unknown portrait photos keep
# the same 16-row (single) or 12-row (tile) height and need only a width correction.
UNKNOWN_MEDIA_PIXEL_SIZE = (1600, 1200)


def media_cell_box(
    pixel_size: tuple[int, int],
    max_width: int,
    max_height: int,
    *,
    tile: bool = False,
    cell: CellSize | None = None,
) -> tuple[int, int]:
    """Return the exact cell box used for an upright source image.

    Single images use textual-image's own ``auto`` geometry, including its
    upscale and max-height behavior. Album tiles retain their existing
    no-upscale rule. Passing the same source dimensions before and after a
    decode therefore reserves precisely the loaded box.
    """
    width_px, height_px = (max(0, int(v)) for v in pixel_size)
    max_width = max(1, int(max_width))
    max_height = max(1, int(max_height))
    if width_px <= 0 or height_px <= 0:
        width_px, height_px = UNKNOWN_MEDIA_PIXEL_SIZE
    terminal = cell or get_cell_size()
    cell_w = max(1, terminal.width)
    cell_h = max(1, terminal.height)
    if not tile:
        return ImageSize(
            width_px,
            height_px,
            width="auto",
            height="auto",
        ).get_cell_size(max_width, max_height, terminal)

    # Existing album geometry: start at max_height, never upscale beyond the
    # source pixels, then cap a wide tile and derive its height from aspect.
    width = max_height * cell_h * width_px / height_px / cell_w
    height = float(max_height)
    scale = min(
        1.0,
        width_px / max(1.0, width * cell_w),
        height_px / max(1.0, height * cell_h),
    )
    box_w = max(1, round(width * scale))
    box_h = max(1, round(height * scale))
    if box_w > max_width:
        box_w = max_width
        box_h = max(1, round(box_w * cell_w * height_px / width_px / cell_h))
    return box_w, box_h
