"""Subject-aware cropping: ringing/loose containment, the human-guard floor,
and subject tightening inside the bar-removed picture rect."""

from __future__ import annotations

import numpy as np
import pytest
from PIL import Image

from dedupe import borders
from dedupe.borders import (
    CropBox,
    adjust_crop_box,
    detect_borders_aggressive,
    detect_borders_in_array,
    detect_colour_bars,
)


def _picture(width: int, height: int, seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    base = rng.integers(70, 230, size=(height, width, 3), dtype=np.uint8)
    base[:, : width // 2, 0] = 200
    return base


def _framed(width, height, *, top=0, bottom=0, left=0, right=0, bar_value=3):
    canvas = np.full((height, width, 3), bar_value, dtype=np.uint8)
    inner = _picture(width - left - right, height - top - bottom)
    canvas[top : height - bottom, left : width - right] = inner
    return canvas


# --- ringing / loose containment regressions ---------------------------------


def test_strict_ringing_stops_before_thin_mast() -> None:
    img = np.full((600, 1000), 140, dtype=np.uint8)
    img[:, 450:550] = 200
    img[:100, :] = 0
    img[100:107, :] = 10
    img[100:107, 450:550] = 200
    assert detect_borders_in_array(img) == (100, 0, 0, 0)


def test_colour_ringing_stops_before_thin_mast() -> None:
    rgb = np.full((600, 1000, 3), 140, dtype=np.uint8)
    rgb[:, 450:550] = (200, 60, 60)
    rgb[:100, :] = 250
    rgb[100:115, :] = 240
    rgb[100:115, 450:550] = (200, 60, 60)
    assert detect_colour_bars(rgb) == (100, 0, 0, 0)


def test_loose_jump_stops_before_thin_arm() -> None:
    img3 = np.full((600, 1000), 140, dtype=np.uint8)
    img3[:100, :] = 0
    img3[100:110, :] = 3
    img3[100:108, :250] = 30
    img3[110:120, :] = 3
    assert detect_borders_in_array(img3) == (100, 0, 0, 0)
    assert detect_borders_aggressive(img3) == (100, 0, 0, 0)


def test_body_tolerance_is_zero_like_faces() -> None:
    # Body top at row 97 enters a top cut at 100: the cut must pull back to
    # the expanded body (90), exactly as a face would.
    body = (0.2, 97 / 1000, 0.5, 0.6)
    expanded = (0.19, 90 / 1000, 0.51, 0.61)
    result = borders._guard_chrome_and_colour((100, 0, 0, 0), [(body, False, expanded)], 1000, 1000)
    assert result == (90, 0, 0, 0)


# --- conditional floor --------------------------------------------------------


def test_conditional_floor_honors_crossing_subject() -> None:
    # Raw subject crosses the proven floor cut: guarded cut wins.
    boxes = [(0.1, 0.05, 0.5, 0.5)]
    guarded = (50, 0, 0, 0)
    floor = (100, 0, 0, 0)
    assert borders._conditional_floor(guarded, floor, boxes, 1000, 1000) == (50, 0, 0, 0)
    # Subject clear of the cut zone: the proven floor still applies.
    clear = [(0.1, 0.2, 0.5, 0.5)]
    assert borders._conditional_floor(guarded, floor, clear, 1000, 1000) == (100, 0, 0, 0)


def test_guard_unavailable_fails_closed_to_strict_black(monkeypatch) -> None:
    # A white colour frame with no guard available must not be suggested:
    # only strict black bars survive without a person check.
    monkeypatch.setattr(borders, "_human_guard_available", lambda: False)
    monkeypatch.setattr(borders, "_human_guard_boxes_pair", lambda _rgb: None)
    image = Image.new("RGB", (640, 800), (255, 255, 255))
    image.paste(Image.fromarray(_picture(560, 580)), (40, 120))
    boxes = borders._boxes_for(image, evidence="name")
    assert boxes == {"conservative": None, "balanced": None, "aggressive": None}


# --- subject tightening -------------------------------------------------------


def test_tighten_cut_centers_on_subject_within_picture() -> None:
    # Picture rect is the whole 1000x1000 frame; subject sits upper-left.
    boxes = [(0.05, 0.05, 0.35, 0.45)]
    cut, tightened = borders._tighten_cut((0, 0, 0, 0), boxes, 1000, 1000, "balanced")
    assert tightened
    top, bottom, left, right = cut
    # Cut thicknesses: the crop still contains the expanded subject (left
    # edge at or before x=50, right edge at or after x=350, and so on)...
    assert left <= 50 and top <= 50
    assert right <= 1000 - 350 and bottom <= 1000 - 450
    # ...with the empty right/bottom picture trimmed away.
    assert right > 0 and bottom > 0


@pytest.mark.parametrize("level", ["conservative"])
def test_tighten_cut_never_tightens_conservative(level) -> None:
    boxes = [(0.05, 0.05, 0.35, 0.45)]
    cut, tightened = borders._tighten_cut((10, 10, 10, 10), boxes, 1000, 1000, level)
    assert not tightened
    assert cut == (10, 10, 10, 10)


def test_tighten_cut_no_subject_or_full_frame_is_noop() -> None:
    assert borders._tighten_cut((10, 10, 10, 10), [], 1000, 1000, "balanced") == (
        (10, 10, 10, 10),
        False,
    )
    full = [(0.0, 0.0, 1.0, 1.0)]
    assert borders._tighten_cut((0, 0, 0, 0), full, 1000, 1000, "aggressive") == (
        (0, 0, 0, 0),
        False,
    )


def test_tighten_cut_rejects_subject_outside_picture() -> None:
    # Subject reaches into the bar strip: tightening must not invent a box.
    boxes = [(0.1, 0.0, 0.5, 0.4)]
    cut, tightened = borders._tighten_cut((100, 0, 0, 0), boxes, 1000, 1000, "balanced")
    assert not tightened
    assert cut == (100, 0, 0, 0)


def test_boxes_for_tightens_balanced_and_aggressive_only(monkeypatch) -> None:
    monkeypatch.setattr(borders, "_human_guard_available", lambda: True)
    # One subject, expanded box upper-left inside a letterboxed picture.
    raw = (0.10, 0.30, 0.30, 0.55)
    expanded = (0.08, 0.27, 0.32, 0.57)
    monkeypatch.setattr(
        borders, "_human_guard_boxes_pair", lambda _rgb: ([(raw, True, expanded)], [expanded])
    )
    canvas = _framed(1000, 1000, top=100, bottom=100)
    boxes = borders._boxes_for(Image.fromarray(canvas, "RGB"))
    conservative = boxes["conservative"]
    balanced = boxes["balanced"]
    aggressive = boxes["aggressive"]
    assert conservative is not None and balanced is not None and aggressive is not None
    # Conservative is the bar-only picture rect.
    assert (conservative.top, conservative.bottom) == (100, 900)
    # Balanced/aggressive contain the whole expanded subject...
    for box in (balanced, aggressive):
        assert box.top <= int(expanded[1] * 1000)
        assert box.bottom >= int(expanded[3] * 1000 + 0.999)
        assert box.left <= int(expanded[0] * 1000)
        assert box.right >= int(expanded[2] * 1000 + 0.999)
        assert "subject_tightened" in box.provenance
    # ...and aggressive never crops less than balanced on any edge.
    assert aggressive.top >= balanced.top and aggressive.bottom <= balanced.bottom
    assert aggressive.left >= balanced.left and aggressive.right <= balanced.right


# --- video parity -------------------------------------------------------------


def test_even_shrink_refuses_subject_spanning_odd_width() -> None:
    boxes = [(0.0, 0.25, 1.0, 0.75)]
    assert borders._even_shrink(0, 200, 1001, 800, boxes, 1001, 1000) is None


def test_even_shrink_takes_pixel_from_larger_margin_side() -> None:
    # Subject hugs the right edge: the spare pixel comes off the left.
    boxes = [(0.7, 0.2, 1.0, 0.8)]
    assert borders._even_shrink(0, 0, 1001, 600, boxes, 1001, 600) == (1, 0, 1001, 600)


def test_adjust_crop_box_grows_outward_to_even() -> None:
    suggestion = CropBox(10, 100, 1001, 500, 1001, 600)
    out = adjust_crop_box(
        suggestion, {"left": 10, "top": 100, "right": 1001, "bottom": 500}, video=True
    )
    assert (out.left, out.right) == (9, 1001)
    assert (out.right - out.left) % 2 == 0
