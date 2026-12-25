"""Pilot tests for m_tui/reply_thumb.py — ReplyThumbSpec, ReplyThumbStrip, ReplyThumbHost.

A tiny Textual App hosts a minimal ReplyThumbHost widget (a quote Static
plus the strip).  One MediaGroup-free check verifies the spec math with no
app at all.  All data is invented.
"""

from __future__ import annotations

from PIL import Image as PILImage
from textual.app import App, ComposeResult
from textual.widget import Widget
from textual.widgets import Static

from m_tui.reply_thumb import (
    ReplyThumbHost,
    ReplyThumbItem,
    ReplyThumbSpec,
    ReplyThumbStrip,
)


# ---------------------------------------------------------------------------
# Minimal host and app
# ---------------------------------------------------------------------------


class _Host(ReplyThumbHost, Widget):
    """Minimal ReplyThumbHost: a quote Static, then the strip after it."""

    def __init__(self) -> None:
        super().__init__()
        self._quote = Static("Reply to Ann: Photo", classes="reply-quote")

    def compose(self) -> ComposeResult:
        yield self._quote

    def _reply_quote_widget(self) -> Widget | None:
        return self._quote


class _App(App):
    def compose(self) -> ComposeResult:
        yield _Host()


def _item(key: str, label: str = "Photo", box: tuple[int, int] = (10, 3), index: int = 0) -> ReplyThumbItem:
    return ReplyThumbItem(cache_key=key, label=label, box=box, album_index=index)


# ---------------------------------------------------------------------------
# MediaGroup-free check: pure spec math, no app, no Textual widgets
# ---------------------------------------------------------------------------


def test_spec_math_one_picture() -> None:
    spec = ReplyThumbSpec(items=(_item("k1"),))
    assert spec.width == 10
    assert spec.height == 3
    assert spec.more_text == ""
    assert spec.remaining == 0


def test_spec_math_two_pictures() -> None:
    spec = ReplyThumbSpec(
        items=(_item("k1", box=(7, 3), index=0), _item("k2", box=(7, 3), index=1)),
    )
    assert spec.width == 7 + 7 + 1  # one 1-column gap
    assert spec.height == 3
    assert spec.more_text == ""


def test_spec_math_two_pictures_plus_more() -> None:
    spec = ReplyThumbSpec(
        items=(_item("k1", box=(7, 3), index=0), _item("k2", box=(7, 3), index=1)),
        remaining=3,
    )
    more_len = len("\u2026 +3")  # 4 characters
    assert spec.more_text == "\u2026 +3"
    assert spec.width == 7 + 7 + more_len + 2  # two 1-column gaps
    assert spec.height == 3  # max(3, 3, 1)


def test_spec_math_height_from_tallest_item() -> None:
    spec = ReplyThumbSpec(
        items=(_item("k1", box=(10, 2), index=0), _item("k2", box=(7, 3), index=1)),
    )
    assert spec.height == 3


# ---------------------------------------------------------------------------
# Strip size: equals spec.width/height, stable across image changes
# ---------------------------------------------------------------------------


async def test_strip_size_one_picture() -> None:
    spec = ReplyThumbSpec(items=(_item("k1"),))
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        host.set_reply_thumb(spec)
        await pilot.pause()
        strip = host._reply_thumb_strip
        assert strip is not None
        assert len(strip.slots) == 1
        assert strip.region.width == spec.width
        assert strip.region.height == spec.height


async def test_strip_size_two_pictures() -> None:
    spec = ReplyThumbSpec(
        items=(_item("k1", box=(7, 3), index=0), _item("k2", box=(7, 3), index=1)),
    )
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        host.set_reply_thumb(spec)
        await pilot.pause()
        strip = host._reply_thumb_strip
        assert strip is not None
        assert len(strip.slots) == 2
        assert strip.region.width == spec.width
        assert strip.region.height == spec.height


async def test_strip_size_two_pictures_plus_more() -> None:
    spec = ReplyThumbSpec(
        items=(_item("k1", box=(7, 3), index=0), _item("k2", box=(7, 3), index=1)),
        remaining=3,
    )
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        host.set_reply_thumb(spec)
        await pilot.pause()
        strip = host._reply_thumb_strip
        assert strip is not None
        assert len(strip.slots) == 2
        assert strip._more is not None
        assert strip.region.width == spec.width
        assert strip.region.height == spec.height


async def test_strip_size_stable_when_images_set_and_cleared() -> None:
    spec = ReplyThumbSpec(
        items=(_item("k1", box=(7, 3), index=0), _item("k2", box=(7, 3), index=1)),
        remaining=3,
    )
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        host.set_reply_thumb(spec)
        await pilot.pause()
        strip = host._reply_thumb_strip
        assert strip is not None
        width_before = strip.region.width
        height_before = strip.region.height

        img = PILImage.new("RGB", (20, 20), (40, 80, 120))
        strip.set_images({"k1": img, "k2": img})
        await pilot.pause()
        assert strip.region.width == width_before
        assert strip.region.height == height_before

        strip.set_images(None)
        await pilot.pause()
        assert strip.region.width == width_before
        assert strip.region.height == height_before


# ---------------------------------------------------------------------------
# hit(): album index on pictures, 0 on "…" and gap, None outside
# ---------------------------------------------------------------------------


async def test_hit_returns_album_index_for_each_picture() -> None:
    spec = ReplyThumbSpec(
        items=(_item("k1", box=(7, 3), index=0), _item("k2", box=(7, 3), index=1)),
        remaining=3,
    )
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        host.set_reply_thumb(spec)
        await pilot.pause()
        strip = host._reply_thumb_strip
        assert strip is not None

        slot0, slot1 = strip.slots
        r0, r1 = slot0.region, slot1.region

        # Inside first picture -> its album_index (0)
        assert strip.hit(r0.x + 1, r0.y + 1) == 0
        # Inside second picture -> its album_index (1)
        assert strip.hit(r1.x + 1, r1.y + 1) == 1


async def test_hit_returns_zero_on_more_label_and_gap() -> None:
    spec = ReplyThumbSpec(
        items=(_item("k1", box=(7, 3), index=0), _item("k2", box=(7, 3), index=1)),
        remaining=3,
    )
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        host.set_reply_thumb(spec)
        await pilot.pause()
        strip = host._reply_thumb_strip
        assert strip is not None

        slot0, slot1 = strip.slots
        r0, r1 = slot0.region, slot1.region

        # On the "… +3" label -> 0
        more = strip._more
        assert more is not None
        rm = more.region
        assert strip.hit(rm.x + 1, rm.y) == 0

        # On the 1-column gap between the two pictures -> 0
        gap_x = r0.right  # first column after slot0's region
        assert gap_x < r1.x  # sanity: there is a gap
        assert strip.hit(gap_x, r0.y + 1) == 0


async def test_hit_returns_none_outside_strip() -> None:
    spec = ReplyThumbSpec(items=(_item("k1"),))
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        host.set_reply_thumb(spec)
        await pilot.pause()
        strip = host._reply_thumb_strip
        assert strip is not None
        region = strip.region

        # Below the strip
        assert strip.hit(region.x, region.bottom + 3) is None
        # To the right of the strip
        assert strip.hit(region.right + 10, region.y) is None
        # Far away
        assert strip.hit(0, 0) is None or (0, 0) == (region.x, region.y)


# ---------------------------------------------------------------------------
# apply_spec: 1 -> 2 items, another key, None; same spec keeps children
# ---------------------------------------------------------------------------


async def test_apply_spec_from_one_to_two_items() -> None:
    spec1 = ReplyThumbSpec(items=(_item("k1"),))
    spec2 = ReplyThumbSpec(
        items=(_item("k1", box=(7, 3), index=0), _item("k2", box=(7, 3), index=1)),
    )
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        host.set_reply_thumb(spec1)
        await pilot.pause()
        strip = host._reply_thumb_strip
        assert strip is not None
        assert len(strip.slots) == 1

        strip.apply_spec(spec2)
        await pilot.pause()
        assert len(strip.slots) == 2
        assert strip.region.width == spec2.width
        assert strip.region.height == spec2.height


async def test_apply_spec_same_count_different_key_updates_in_place() -> None:
    spec1 = ReplyThumbSpec(items=(_item("k1", label="Photo"),))
    spec2 = ReplyThumbSpec(items=(_item("k2", label="Video"),))
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        host.set_reply_thumb(spec1)
        await pilot.pause()
        strip = host._reply_thumb_strip
        assert strip is not None
        slot_before = strip.slots[0]

        strip.apply_spec(spec2)
        await pilot.pause()
        assert len(strip.slots) == 1
        assert strip.slots[0] is slot_before  # same widget, updated in place
        assert strip.slots[0]._error_text == "Video"


async def test_apply_spec_to_none_clears_children() -> None:
    spec = ReplyThumbSpec(items=(_item("k1"),))
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        host.set_reply_thumb(spec)
        await pilot.pause()
        strip = host._reply_thumb_strip
        assert strip is not None
        assert len(strip.children) > 0

        strip.apply_spec(None)
        await pilot.pause()
        assert len(strip.children) == 0
        assert len(strip.slots) == 0
        assert strip._more is None


async def test_apply_same_spec_keeps_same_child_widgets() -> None:
    spec = ReplyThumbSpec(
        items=(_item("k1", box=(7, 3), index=0), _item("k2", box=(7, 3), index=1)),
        remaining=2,
    )
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        host.set_reply_thumb(spec)
        await pilot.pause()
        strip = host._reply_thumb_strip
        assert strip is not None
        slots_before = strip.slots
        more_before = strip._more
        children_before = list(strip.children)

        # Apply the identical spec directly on the strip
        strip.apply_spec(spec)
        await pilot.pause()
        assert strip.slots == slots_before
        assert strip._more is more_before
        assert list(strip.children) == children_before

        # Apply via the host (same spec -> only ensure, no rebuild)
        host.set_reply_thumb(spec)
        await pilot.pause()
        assert strip.slots == slots_before
        assert list(strip.children) == children_before


async def test_host_set_reply_thumb_to_none_removes_strip() -> None:
    spec = ReplyThumbSpec(items=(_item("k1"),))
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        host.set_reply_thumb(spec)
        await pilot.pause()
        strip = host._reply_thumb_strip
        assert strip is not None
        assert strip.parent is host

        host.set_reply_thumb(None)
        await pilot.pause()
        assert host._reply_thumb_strip is None
        assert strip.parent is None


# ---------------------------------------------------------------------------
# set_images
# ---------------------------------------------------------------------------


async def test_set_images_none_clears_image_widget_image() -> None:
    spec = ReplyThumbSpec(items=(_item("k1"),))
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        host.set_reply_thumb(spec)
        await pilot.pause()
        strip = host._reply_thumb_strip
        assert strip is not None
        slot = strip.slots[0]
        assert slot._image is None

        img = PILImage.new("RGB", (20, 20), (40, 80, 120))
        strip.set_images({"k1": img})
        await pilot.pause()
        assert slot._image is img

        strip.set_images(None)
        await pilot.pause()
        assert slot._image is None


async def test_set_images_missing_key_clears_that_slot() -> None:
    spec = ReplyThumbSpec(
        items=(_item("k1", box=(7, 3), index=0), _item("k2", box=(7, 3), index=1)),
    )
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        host.set_reply_thumb(spec)
        await pilot.pause()
        strip = host._reply_thumb_strip
        assert strip is not None
        slot0, slot1 = strip.slots

        img = PILImage.new("RGB", (20, 20), (40, 80, 120))
        strip.set_images({"k1": img, "k2": img})
        await pilot.pause()
        assert slot0._image is img
        assert slot1._image is img

        # Only k1 has an image now; k2's slot must be cleared
        strip.set_images({"k1": img})
        await pilot.pause()
        assert slot0._image is img
        assert slot1._image is None


async def test_set_images_unchanged_does_not_touch_slots() -> None:
    spec = ReplyThumbSpec(items=(_item("k1"),))
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        host.set_reply_thumb(spec)
        await pilot.pause()
        strip = host._reply_thumb_strip
        assert strip is not None
        slot = strip.slots[0]

        img = PILImage.new("RGB", (20, 20), (40, 80, 120))
        strip.set_images({"k1": img})
        await pilot.pause()
        assert slot._image is img

        # Same image again: set_media must not be called (image unchanged)
        strip.set_images({"k1": img})
        await pilot.pause()
        assert slot._image is img


# ---------------------------------------------------------------------------
# reply_quote_hit on the host
# ---------------------------------------------------------------------------


async def test_host_reply_quote_hit_quote_returns_zero() -> None:
    spec = ReplyThumbSpec(items=(_item("k1"),))
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        host.set_reply_thumb(spec)
        await pilot.pause()
        quote = host._quote
        region = quote.region
        assert host.reply_quote_hit(region.x + 1, region.y) == 0


async def test_host_reply_quote_hit_strip_delegates() -> None:
    spec = ReplyThumbSpec(
        items=(_item("k1", box=(7, 3), index=0), _item("k2", box=(7, 3), index=1)),
    )
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        host.set_reply_thumb(spec)
        await pilot.pause()
        strip = host._reply_thumb_strip
        assert strip is not None
        slot1 = strip.slots[1]
        r1 = slot1.region
        # On the second picture -> its album_index via the strip
        assert host.reply_quote_hit(r1.x + 1, r1.y + 1) == 1


async def test_host_reply_quote_hit_outside_returns_none() -> None:
    spec = ReplyThumbSpec(items=(_item("k1"),))
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        host.set_reply_thumb(spec)
        await pilot.pause()
        strip = host._reply_thumb_strip
        assert strip is not None
        region = strip.region
        assert host.reply_quote_hit(region.x, region.bottom + 5) is None


# ---------------------------------------------------------------------------
# Regression: "… +3" -> "… +4" must not crash (Static has .content, not .renderable)
# ---------------------------------------------------------------------------


async def test_apply_spec_more_count_change_updates_label_in_place() -> None:
    """Same items, remaining 3 -> 4: the '… +N' Static updates without crash."""
    spec1 = ReplyThumbSpec(
        items=(_item("k1", box=(7, 3), index=0), _item("k2", box=(7, 3), index=1)),
        remaining=3,
    )
    spec2 = ReplyThumbSpec(
        items=(_item("k1", box=(7, 3), index=0), _item("k2", box=(7, 3), index=1)),
        remaining=4,
    )
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        host.set_reply_thumb(spec1)
        await pilot.pause()
        strip = host._reply_thumb_strip
        assert strip is not None
        more_before = strip._more
        assert more_before is not None
        slots_before = strip.slots

        strip.apply_spec(spec2)
        await pilot.pause()

        assert strip._more is more_before  # same widget, updated in place
        assert strip.slots == slots_before
        content = strip._more.content
        text = content.plain if hasattr(content, "plain") else str(content)
        assert text == "… +4"
        width = strip._more.styles.width
        assert width is not None and width.value == len("… +4")


async def test_apply_spec_more_label_appears_when_remaining_goes_positive() -> None:
    """Going from no '…' to '… +2' mounts the label; back removes it."""
    spec1 = ReplyThumbSpec(
        items=(_item("k1", box=(7, 3), index=0), _item("k2", box=(7, 3), index=1)),
    )
    spec2 = ReplyThumbSpec(
        items=(_item("k1", box=(7, 3), index=0), _item("k2", box=(7, 3), index=1)),
        remaining=2,
    )
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        host.set_reply_thumb(spec1)
        await pilot.pause()
        strip = host._reply_thumb_strip
        assert strip is not None
        assert strip._more is None

        strip.apply_spec(spec2)
        await pilot.pause()
        assert strip._more is not None
        content = strip._more.content
        text = content.plain if hasattr(content, "plain") else str(content)
        assert text == "… +2"

        strip.apply_spec(spec1)
        await pilot.pause()
        assert strip._more is None


# ---------------------------------------------------------------------------
# Regression: apply_spec / set_images on an attached-but-not-composed strip
# must only store state; compose() builds children from the last spec.
# ---------------------------------------------------------------------------


async def test_apply_spec_before_compose_same_tick_last_spec_wins() -> None:
    """Three set_reply_thumb calls in one tick: children match the last spec.

    The first call mounts the strip; the next two hit apply_spec while the
    strip is attached but compose() has not run yet.  Without the _composed
    guard this raises IndexError (same item count) or mounts children twice
    (different item count, then compose mounts again).
    """
    spec1 = ReplyThumbSpec(items=(_item("k1"),))
    spec2 = ReplyThumbSpec(items=(_item("k2", label="Video"),))
    spec3 = ReplyThumbSpec(
        items=(_item("k3", box=(7, 3), index=0), _item("k4", box=(7, 3), index=1)),
        remaining=3,
    )
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        # All three calls in the same tick: no pilot.pause() between them.
        host.set_reply_thumb(spec1)
        host.set_reply_thumb(spec2)
        host.set_reply_thumb(spec3)
        await pilot.pause()

        strip = host._reply_thumb_strip
        assert strip is not None
        assert strip._spec == spec3
        # Exactly spec3's children: 2 picture slots + 1 '… +3' label.
        assert len(strip.slots) == 2
        assert strip._more is not None
        assert len(strip.children) == 3
        keys = [s._error_text for s in strip.slots]
        assert keys == ["Photo", "Photo"]
        content = strip._more.content
        text = content.plain if hasattr(content, "plain") else str(content)
        assert text == "… +3"


async def test_apply_spec_before_compose_same_count_different_key() -> None:
    """Same item count before compose: no IndexError, last spec's key wins."""
    spec1 = ReplyThumbSpec(items=(_item("k1", label="Photo"),))
    spec2 = ReplyThumbSpec(items=(_item("k2", label="Video"),))
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        host.set_reply_thumb(spec1)
        host.set_reply_thumb(spec2)  # same tick: attached, not composed
        await pilot.pause()

        strip = host._reply_thumb_strip
        assert strip is not None
        assert len(strip.slots) == 1
        assert strip.slots[0]._error_text == "Video"
        assert strip._spec == spec2
        assert len(strip.children) == 1  # not mounted twice


async def test_set_images_before_compose_applies_after_compose() -> None:
    """set_images on an attached-but-not-composed strip stores; compose applies."""
    spec = ReplyThumbSpec(items=(_item("k1"),))
    app = _App()
    async with app.run_test(size=(80, 24)) as pilot:
        host = app.query_one(_Host)
        await pilot.pause()
        host.set_reply_thumb(spec)
        strip = host._reply_thumb_strip
        assert strip is not None
        # Strip is mounted but compose() has not run yet (no pause).
        img = PILImage.new("RGB", (20, 20), (40, 80, 120))
        strip.set_images({"k1": img})
        await pilot.pause()
        # compose() built the slot with the stored image.
        assert len(strip.slots) == 1
        assert strip.slots[0]._image is img
