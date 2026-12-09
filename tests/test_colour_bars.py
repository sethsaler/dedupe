"""Bars of any flat colour, and what the aggressive level may call a bar.

A picture set on white, gray or a colour is framed as surely as one on
black. What must stay uncropped is a page's own margin, a backdrop behind
a subject, a sky that shades away, and any dark part of a picture.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw

from dedupe.borders import CropBox, detect_colour_bars, detect_crop_levels

WHITE = (255, 255, 255)


def _picture(width: int, height: int, seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    base = rng.integers(70, 230, size=(height, width, 3), dtype=np.uint8)
    base[:, : width // 2, 0] = 200
    return base


def _on(colour, size, box, seed: int = 0) -> Image.Image:
    """A picture filling ``box`` (left, top, right, bottom) of a flat canvas."""
    left, top, right, bottom = box
    image = Image.new("RGB", size, colour)
    image.paste(Image.fromarray(_picture(right - left, bottom - top, seed)), (left, top))
    return image


def _levels(image: Image.Image, path: Path, **save):
    image.save(path, **save)
    return detect_crop_levels(path)


@pytest.mark.parametrize(
    "colour", [WHITE, (128, 128, 132), (250, 244, 225), (52, 120, 200)],
    ids=["white", "gray", "cream", "blue"],
)
def test_flat_frame_of_any_colour_is_cropped_at_every_level(tmp_path: Path, colour) -> None:
    levels = _levels(_on(colour, (640, 800), (40, 120, 600, 700)), tmp_path / "framed.png")
    assert levels["conservative"] == CropBox(40, 120, 600, 700, 640, 800)
    assert levels["balanced"] == levels["conservative"]
    assert levels["aggressive"] == levels["conservative"]


def test_white_letterbox_in_a_jpeg_leaves_no_hairline(tmp_path: Path) -> None:
    # 260 and 940 fall inside 8-row blocks, so the bar's last rows ring.
    levels = _levels(
        _on(WHITE, (900, 1200), (0, 260, 900, 940)), tmp_path / "story.jpg", quality=90
    )
    box = levels["balanced"]
    assert box is not None
    assert 260 <= box.top <= 262 and 938 <= box.bottom <= 940
    assert (box.left, box.right) == (0, 900)


def test_collage_loses_its_frame_and_keeps_its_divider(tmp_path: Path) -> None:
    image = _on(WHITE, (800, 1000), (50, 60, 750, 940))
    ImageDraw.Draw(image).rectangle([50, 490, 749, 509], fill=WHITE)  # between two photos
    assert _levels(image, tmp_path / "collage.png")["balanced"] == CropBox(
        50, 60, 750, 940, 800, 1000
    )


def test_frame_side_goes_though_its_other_side_cannot(tmp_path: Path) -> None:
    # The right of the picture is as white as the canvas for most of its
    # height, so no edge shows there and that margin stays; it stands at the
    # edge of what is kept, between nothing, and is no page showing through.
    image = _on(WHITE, (1000, 800), (150, 0, 850, 800))
    ImageDraw.Draw(image).rectangle([700, 0, 849, 500], fill=WHITE)
    assert _levels(image, tmp_path / "pale.png")["balanced"] == CropBox(
        150, 0, 1000, 800, 1000, 800
    )


def test_frame_behind_a_hairline_at_the_edge_is_still_a_frame(tmp_path: Path) -> None:
    # One dark column outside the white margin, as an export a pixel wide leaves.
    image = _on(WHITE, (1000, 800), (150, 0, 820, 800))
    ImageDraw.Draw(image).line([999, 0, 999, 799], fill=(30, 30, 30))
    assert _levels(image, tmp_path / "edged.png")["conservative"] == CropBox(
        150, 0, 820, 800, 1000, 800
    )


def test_frame_inside_a_frame_loses_both(tmp_path: Path) -> None:
    image = _on((128, 128, 132), (800, 1000), (100, 120, 700, 880))
    canvas = Image.new("RGB", (900, 1100), WHITE)
    canvas.paste(image, (50, 50))
    assert _levels(canvas, tmp_path / "matted.png")["conservative"] == CropBox(
        150, 170, 750, 930, 900, 1100
    )


def test_a_pages_margin_is_not_a_frame(tmp_path: Path) -> None:
    # Paragraphs and a picture inset on a white page: white comes back
    # between every line, so it is the page, not a bar around the content.
    image = _on(WHITE, (800, 1200), (40, 500, 760, 900))
    draw = ImageDraw.Draw(image)
    for top in (*range(60, 460, 50), *range(940, 1160, 50)):
        draw.rectangle([40, top, 760, top + 28], fill=(30, 30, 30))
    levels = _levels(image, tmp_path / "page.png")
    assert levels == {"conservative": None, "balanced": None, "aggressive": None}


def test_backdrop_behind_a_subject_is_not_a_bar(tmp_path: Path) -> None:
    # A seamless white backdrop behind a figure: no straight side of it runs
    # along half of any row or column, however much of the frame it fills.
    image = Image.new("RGB", (900, 1200), WHITE)
    figure = Image.fromarray(_picture(700, 1000))
    outline = Image.new("L", (700, 1000), 0)
    ImageDraw.Draw(outline).ellipse([0, 0, 699, 1399], fill=255)  # head and shoulders
    image.paste(figure, (100, 200), outline)
    levels = _levels(image, tmp_path / "studio.png")
    assert levels == {"conservative": None, "balanced": None, "aggressive": None}


def test_picture_to_one_side_of_a_canvas_loses_every_margin(tmp_path: Path) -> None:
    # A third of the canvas wide: the sides are bars at once (the picture
    # runs most of their length), the band above it only after they go.
    image = _on(WHITE, (900, 1200), (300, 300, 600, 1200))
    assert _levels(image, tmp_path / "offset.png")["conservative"] == CropBox(
        300, 300, 600, 1200, 900, 1200
    )


def test_sky_that_shades_away_is_not_a_bar(tmp_path: Path) -> None:
    # Every row is one colour and drifts past the tolerance a little at a
    # time: the colour is left behind, but no row steps off the one before.
    canvas = _picture(800, 1000)
    ramp = np.linspace(0, 90, 400)[:, None]
    canvas[:400] = (np.array([120, 150, 160]) + ramp).astype(np.uint8)[:, None, :]
    levels = _levels(Image.fromarray(canvas), tmp_path / "sky.png")
    assert levels == {"conservative": None, "balanced": None, "aggressive": None}


def test_bar_beside_a_pale_picture_past_a_soft_edge(tmp_path: Path) -> None:
    # A hazy sky barely off white, behind three rows the edge's ringing left
    # between the two. Measured from those rows the sky is no step at all;
    # measured from the bar's last flat row it is.
    canvas = np.full((600, 800, 3), 255, dtype=np.uint8)
    canvas[100:103] = 246
    canvas[100:103, ::10] = 200
    canvas[103:] = np.random.default_rng(5).integers(236, 241, size=(497, 800, 1))
    image = Image.fromarray(canvas)
    hill = Image.new("L", (800, 600), 0)
    ImageDraw.Draw(hill).ellipse([100, 380, 699, 899], fill=255)  # no straight side to it
    image.paste(Image.fromarray(_picture(800, 600)), (0, 0), hill)
    levels = _levels(image, tmp_path / "haze.png")
    assert levels["conservative"] == CropBox(0, 103, 800, 600, 800, 600)


def test_transparent_canvas_is_not_a_white_frame(tmp_path: Path) -> None:
    image = Image.new("RGBA", (400, 400), (0, 0, 0, 0))
    image.paste(Image.fromarray(_picture(240, 240)).convert("RGBA"), (80, 80))
    levels = _levels(image, tmp_path / "sticker.png")
    assert levels == {"conservative": None, "balanced": None, "aggressive": None}


def test_strip_holding_an_icon_needs_aggressive(tmp_path: Path) -> None:
    image = _on(WHITE, (900, 1200), (0, 0, 900, 1110))
    ImageDraw.Draw(image).ellipse([840, 1140, 870, 1170], fill=(90, 90, 90))  # a mute button
    levels = _levels(image, tmp_path / "muted.png")
    assert levels["conservative"] is None and levels["balanced"] is None
    assert levels["aggressive"] == CropBox(0, 0, 900, 1110, 900, 1200)


def test_caption_under_a_picture_stays_at_every_level(tmp_path: Path) -> None:
    # A meme's words on white are the point of it, not ink riding in a bar.
    image = _on(WHITE, (900, 1200), (0, 0, 900, 900))
    draw = ImageDraw.Draw(image)
    for top in (950, 1010, 1070):
        for left in range(60, 840, 26):
            draw.rectangle([left, top, left + 15, top + 36], fill=(20, 20, 20))
    levels = _levels(image, tmp_path / "meme.png")
    assert levels == {"conservative": None, "balanced": None, "aggressive": None}


def test_interface_owns_its_edge_unless_the_colour_frames_the_picture() -> None:
    frame = np.asarray(_on((52, 120, 200), (640, 800), (0, 90, 640, 800)))
    assert detect_colour_bars(frame) == (90, 0, 0, 0)
    # Under a cut-away status bar, a flat band above the picture is the
    # picture's own sky as far as anyone can tell.
    assert detect_colour_bars(frame, interface=(True, False)) is None
    framed = np.asarray(_on((52, 120, 200), (640, 800), (40, 90, 600, 800)))
    assert detect_colour_bars(framed, interface=(True, False)) == (90, 0, 40, 40)


# --- the aggressive level -----------------------------------------------------


def _dark_scene(width: int, height: int) -> np.ndarray:
    """A picture whose top is a dark, textured beam: dark, never empty."""
    canvas = _picture(width, height)
    rng = np.random.default_rng(3)
    beam = 30 + 14 * np.sin(np.arange(width) / 23.0)[None, :] + rng.normal(0, 3, (160, width))
    beam += np.linspace(0, 18, 160)[:, None]
    canvas[:160] = np.clip(beam, 0, 255).astype(np.uint8)[:, :, None]
    return canvas


def test_dark_part_of_a_picture_is_not_an_aggressive_bar(tmp_path: Path) -> None:
    levels = _levels(Image.fromarray(_dark_scene(800, 1000)), tmp_path / "beam.png")
    assert levels == {"conservative": None, "balanced": None, "aggressive": None}


def test_dark_sky_without_a_ruled_edge_is_not_an_aggressive_bar(tmp_path: Path) -> None:
    # Flat dark gray for 150 rows, then a roofline falling across the frame
    # over the next forty: empty, and followed by picture, but where the
    # dark stops only a third of the row has stepped off it.
    canvas = _picture(800, 1000)
    canvas[:300] = 52
    for x in range(800):
        canvas[150 + (x * 40) // 800 : 300, x] = 180
    levels = _levels(Image.fromarray(canvas), tmp_path / "night.png")
    assert levels == {"conservative": None, "balanced": None, "aggressive": None}


def test_hairline_bar_is_aggressive_only(tmp_path: Path) -> None:
    canvas = _picture(1200, 1500)
    canvas[:, :3] = 2  # three black columns: under the balanced minimum
    levels = _levels(Image.fromarray(canvas), tmp_path / "hairline.png")
    assert levels["conservative"] is None and levels["balanced"] is None
    assert levels["aggressive"] == CropBox(3, 0, 1200, 1500, 1200, 1500)


def test_dark_ceiling_without_ruled_edge_is_not_balanced_bar(tmp_path: Path) -> None:
    # Dark gray ceiling / night sky (luma 36 > DARK_LUMA) drifting gradually into scene
    # without a ruled edge must stay uncropped at balanced as well as aggressive.
    canvas = _picture(800, 1000)
    canvas[:300] = 36
    for x in range(800):
        canvas[160 + (x * 40) // 800 : 300, x] = 175
    levels = _levels(Image.fromarray(canvas), tmp_path / "ceiling.png")
    assert levels["conservative"] is None and levels["balanced"] is None
    assert levels["aggressive"] is None


def test_bilateral_gradient_vignette_bars_cropped_but_single_sunset_kept(tmp_path: Path) -> None:
    # Bilateral smooth vignette (e.g. IG Stories gradient) on top & bottom steps cleanly into picture.
    canvas = np.zeros((1000, 800, 3), dtype=np.uint8)
    for y in range(140):
        t = y / 140.0
        canvas[y] = (int(20 + 60 * t), int(10 + 40 * t), int(50 + 90 * t))
        canvas[999 - y] = canvas[y]
    canvas[140:860] = _picture(800, 720)
    levels = _levels(Image.fromarray(canvas), tmp_path / "vignette.png")
    assert levels["balanced"] is not None
    assert abs(levels["balanced"].top - 140) <= 2 and abs(levels["balanced"].bottom - 860) <= 2

    # Single-sided sunset gradient at top only stays uncropped.
    sunset = _picture(800, 1000)
    for y in range(200):
        t = y / 200.0
        sunset[y] = (int(220 - 40 * t), int(110 + 30 * t), int(60 + 20 * t))
    sunset_levels = _levels(Image.fromarray(sunset), tmp_path / "sunset.png")
    assert sunset_levels["balanced"] is None


def test_rounded_corner_outer_artifact_peeled_on_colour_frame(tmp_path: Path) -> None:
    from PIL import ImageDraw

    # Outer 2px rounded mask corners in black around a full cream canvas with picture inside.
    image = _on((240, 236, 226), (800, 1000), (80, 120, 720, 880))
    draw = ImageDraw.Draw(image)
    for corner in ((0, 0, 12, 12), (788, 0, 800, 12), (0, 988, 12, 1000), (788, 988, 800, 1000)):
        draw.rectangle(corner, fill=(0, 0, 0))
    levels = _levels(image, tmp_path / "rounded_card.png")
    assert levels["balanced"] is not None
    assert levels["balanced"].top >= 116 and levels["balanced"].left >= 76


def test_multipass_hairline_page_ground_uses_peeled_bar_colour() -> None:
    # Regression guard for _without_page_ground: outer 1px black hairline wraps a white page
    # whose kept region ALSO contains full-width white paragraph spacing. The white interior
    # colour (not raw black row 0!) must be tested as page ground so the white margins stay!
    image = Image.new("RGB", (600, 800), (255, 255, 255))
    arr = np.asarray(image).copy()
    arr[:1, :] = (10, 10, 10)  # thin hairline at top
    # Two picture blocks separated by wide blank white ground > COLOUR_GROUND_FRACTION
    arr[80:300, 50:550] = _picture(500, 220)
    arr[420:720, 50:550] = _picture(500, 300)
    assert detect_colour_bars(arr) is None


@pytest.mark.parametrize("quality", [75, 80, 85])
def test_white_and_four_sided_frames_survive_web_jpeg_without_halos(
    tmp_path: Path, quality: int
) -> None:
    # Boundaries inside 16-row JPEG 4:2:0 chroma MCUs (260, 298, 95) ring across
    # up to 15 rows at q=75-85; bars must still be found and cut tightly without halos.
    letterbox = _on(WHITE, (900, 1200), (0, 260, 900, 940), seed=7)
    box = _levels(letterbox, tmp_path / f"white_q{quality}.jpg", quality=quality)["balanced"]
    assert box is not None
    assert (box.left, box.right) == (0, 900)
    assert abs(box.top - 260) <= 1 and abs(box.bottom - 940) <= 1

    framed = _on(WHITE, (1290, 2796), (95, 298, 1195, 2498), seed=9)
    fbox = _levels(framed, tmp_path / f"frame_q{quality}.jpg", quality=quality)["balanced"]
    assert fbox is not None
    assert abs(fbox.left - 95) <= 1 and abs(fbox.right - 1195) <= 1
    assert abs(fbox.top - 298) <= 1 and abs(fbox.bottom - 2498) <= 1


@pytest.mark.parametrize("quality", [80, 85])
def test_gradient_and_rounded_corner_bars_survive_jpeg_compression(
    tmp_path: Path, quality: int
) -> None:
    # Bilateral smooth gradient bars at q=80/85 snap cleanly to the picture boundary.
    grad = np.zeros((1200, 900, 3), dtype=np.uint8)
    for y in range(250):
        t = y / 250.0
        grad[y] = (int(40 + 80 * t), int(60 + 60 * t), int(120 + 50 * t))
        grad[1199 - y] = (int(30 + 70 * t), int(50 + 50 * t), int(110 + 40 * t))
    grad[250:950] = _picture(900, 700, seed=13)
    gbox = _levels(Image.fromarray(grad), tmp_path / f"grad_q{quality}.jpg", quality=quality)[
        "balanced"
    ]
    assert gbox is not None
    assert abs(gbox.top - 250) <= 1 and abs(gbox.bottom - 950) <= 1

    # Rounded outer screen corners in a JPEG peel past corner ringing to the exact frame.
    rc = np.full((1200, 900, 3), 240, dtype=np.uint8)
    rc[200:1000, :] = _picture(900, 800, seed=17)
    yy, xx = np.ogrid[:1200, :900]
    for cy, cx in ((24, 24), (24, 875), (1175, 24), (1175, 875)):
        corner = ((yy - cy) ** 2 + (xx - cx) ** 2 > 24**2) & (
            ((yy < 24) if cy == 24 else (yy > 1175))
            & ((xx < 24) if cx == 24 else (xx > 875))
        )
        rc[corner] = (0, 0, 0)
    rbox = _levels(Image.fromarray(rc), tmp_path / f"rc_q{quality}.jpg", quality=quality)[
        "balanced"
    ]
    assert rbox is not None
    assert abs(rbox.top - 200) <= 1 and abs(rbox.bottom - 1000) <= 1


def test_nested_compound_black_and_colour_frames_peel_iteratively(tmp_path: Path) -> None:
    # White mat around a black letterbox peels both layers cleanly.
    c1 = np.full((1200, 1200, 3), 255, dtype=np.uint8)
    c1[60:1140, 60:1140] = 0
    c1[220:980, 60:1140] = _picture(1080, 760, seed=31)
    lv1 = _levels(Image.fromarray(c1), tmp_path / "white_around_black.png")
    b1 = lv1["balanced"]
    assert b1 == CropBox(60, 220, 1140, 980, 1200, 1200)
    assert "colour_bar" in b1.provenance and "black_bar" in b1.provenance
    assert lv1["conservative"] == b1

    # Black letterbox around a white frame peels both layers cleanly.
    c2 = np.zeros((1600, 1200, 3), dtype=np.uint8)
    c2[150:1450, :] = 255
    c2[230:1370, 80:1120] = _picture(1040, 1140, seed=32)
    lv2 = _levels(Image.fromarray(c2), tmp_path / "black_around_white.png")
    b2 = lv2["balanced"]
    assert b2 == CropBox(80, 230, 1120, 1370, 1200, 1600)
    assert "colour_bar" in b2.provenance and "black_bar" in b2.provenance
    assert lv2["conservative"] == b2


def test_frame_drop_shadow_and_inner_hairline_rule_trimmed(tmp_path: Path) -> None:
    # White card frame with 6px subtle drop shadow on bottom and right edges.
    sh = np.full((1200, 900, 3), 255, dtype=np.uint8)
    sh[140:1040, 100:800] = _picture(700, 900, seed=33)
    for k in range(6):
        val = int(175 + (255 - 175) * (k + 1) / 7.0)
        sh[1040 + k, 100 : 800 + k + 1] = val
        sh[140 + k : 1040 + k + 1, 800 + k] = val
    b_sh = _levels(Image.fromarray(sh), tmp_path / "drop_shadow.png")["balanced"]
    assert b_sh == CropBox(100, 140, 800, 1040, 900, 1200)

    # Cream frame with a 1px dark decorative inner rule on all four sides.
    ir = np.full((1200, 900, 3), (245, 240, 228), dtype=np.uint8)
    ir[139:1061, 99:801] = (40, 40, 40)
    ir[140:1060, 100:800] = _picture(700, 920, seed=34)
    b_ir = _levels(Image.fromarray(ir), tmp_path / "inner_rule.png")["balanced"]
    assert b_ir == CropBox(100, 140, 800, 1060, 900, 1200)


def test_vignetted_radial_story_gradient_bars_detected(tmp_path: Path) -> None:
    h, w = 1200, 900
    yy = np.linspace(0, 1, 220)[:, None, None]
    xx = np.linspace(-1, 1, w)[None, :, None]
    vig = 1.0 - 0.18 * (xx**2)
    canvas = np.zeros((h, w, 3), dtype=np.uint8)
    top_g = np.clip((np.array([45, 70, 140]) + yy * np.array([75, 55, 45])) * vig, 0, 255)
    canvas[:220] = top_g.astype(np.uint8)
    canvas[980:] = top_g[::-1].astype(np.uint8)
    canvas[220:980] = _picture(w, 760, seed=35)
    b = _levels(Image.fromarray(canvas), tmp_path / "vignetted_story.png")["balanced"]
    assert b is not None
    assert abs(b.top - 220) <= 1 and abs(b.bottom - 980) <= 1


def test_blurred_still_image_bars_detected_and_bokeh_rejected(tmp_path: Path) -> None:
    from PIL import ImageFilter, ImageOps

    rng = np.random.default_rng(19)
    yy, xx = np.mgrid[:900, :500]
    scene = np.stack(
        [
            np.clip(80 + 90 * np.sin(yy / 140.0) + rng.integers(-35, 35, (900, 500)), 0, 255),
            np.clip(110 + 70 * np.cos(xx / 110.0) + rng.integers(-35, 35, (900, 500)), 0, 255),
            np.clip(130 + 60 * np.sin((yy + xx) / 160.0) + rng.integers(-35, 35, (900, 500)), 0, 255),
        ],
        axis=2,
    ).astype(np.uint8)
    fg = Image.fromarray(scene)
    bg = fg.resize((1600, 900), Image.Resampling.BICUBIC).filter(ImageFilter.GaussianBlur(radius=18))
    bg.paste(fg, (550, 0))
    lv = _levels(bg, tmp_path / "blurred_pillar.jpg", quality=85)
    assert lv["conservative"] is None
    assert lv["balanced"] == CropBox(550, 0, 1050, 900, 1600, 900)
    assert "blurred_bar" in lv["balanced"].provenance

    fg_lb = Image.fromarray(scene.transpose(1, 0, 2))
    bg_lb = fg_lb.resize((900, 1400), Image.Resampling.BICUBIC).filter(
        ImageFilter.GaussianBlur(radius=18)
    )
    bg_lb.paste(fg_lb, (0, 450))
    b_lb = _levels(bg_lb, tmp_path / "blurred_lb.jpg", quality=85)["balanced"]
    assert b_lb == CropBox(0, 450, 900, 950, 900, 1400)
    assert "blurred_bar" in b_lb.provenance

    # Shallow-DOF bokeh portrait (organic curved subject contour) must stay uncropped.
    with Image.open(Path(__file__).parent / "fixtures" / "astronaut.png") as src:
        astro = src.convert("RGB")
    bg_bk = astro.resize((1200, 900), Image.Resampling.BICUBIC).filter(
        ImageFilter.GaussianBlur(radius=16)
    )
    fg_bk = ImageOps.fit(astro, (1200, 900))
    mask = Image.new("L", (1200, 900), 0)
    ImageDraw.Draw(mask).ellipse((350, 100, 850, 880), fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(radius=3))
    bg_bk.paste(fg_bk, (0, 0), mask)
    assert _levels(bg_bk, tmp_path / "bokeh_portrait.jpg", quality=90)["balanced"] is None
