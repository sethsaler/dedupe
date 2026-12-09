"""Phone app controls composited over a picture, including translucent navigation."""

from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageOps

from dedupe.borders import detect_crop_levels, detect_screenshot_chrome


def _story():
    y, x = np.indices((844, 390))
    rng = np.random.default_rng(21)
    light = 108 + 24 * np.sin(y / 41 + x / 19) + 22 * np.sin(y / 19 - x / 57)
    texture = light + rng.normal(0, 18, light.shape)
    return Image.fromarray(np.clip(texture[:, :, None] + [45, 8, -26], 0, 255).astype("uint8"))


def _tabs(draw, centers, y, ink):
    map_tab, chat, camera, stories, play = centers
    draw.ellipse((map_tab - 9, y, map_tab + 9, y + 18), outline=ink, width=3)
    draw.line([(map_tab - 8, y + 15), (map_tab, y + 22), (map_tab + 8, y + 15)], fill=ink, width=3)
    draw.rounded_rectangle((chat - 12, y + 1, chat + 12, y + 20), radius=5, outline=ink, width=3)
    draw.rectangle((camera - 12, y + 2, camera + 12, y + 20), outline=ink, width=3)
    draw.ellipse((camera - 5, y + 6, camera + 5, y + 16), outline=ink, width=2)
    draw.ellipse((stories - 10, y, stories + 10, y + 21), outline=ink, width=3)
    draw.polygon([(play - 9, y), (play + 11, y + 11), (play - 9, y + 22)], outline=ink, width=3)


@pytest.mark.parametrize("home", [False, True])
@pytest.mark.parametrize("light", [False, True])
def test_translucent_tab_bar_crops_at_panel_edge(tmp_path: Path, home, light):
    picture = _story()
    panel_top = 758
    box = (0, panel_top, picture.width, picture.height)
    shade = "white" if light else "black"
    ink = "black" if light else "white"
    panel = picture.crop(box)
    picture.paste(Image.blend(panel, Image.new("RGB", panel.size, shade), 0.45), box)
    draw = ImageDraw.Draw(picture)
    _tabs(draw, (39, 117, 195, 273, 351), 779, ink)
    if home:
        draw.rounded_rectangle((130, 827, 260, 832), radius=3, fill=ink)
    path = tmp_path / "shared.jpg"
    picture.save(path, quality=88)

    crop = detect_crop_levels(path)["balanced"]
    assert crop is not None and crop.chrome == ("bottom",)
    assert abs(crop.bottom - panel_top) <= 3


@pytest.mark.parametrize("buttons", ["white", (195, 195, 195)], ids=["white", "faded"])
def test_story_reply_on_full_bleed_photo_ends_at_field_outline(tmp_path: Path, buttons):
    with Image.open(Path(__file__).parent / "fixtures" / "astronaut.png") as source:
        picture = ImageOps.fit(source.convert("RGB"), (390, 844))
    draw = ImageDraw.Draw(picture)
    draw.rounded_rectangle((17, 765, 277, 807), radius=21, outline="white", width=2)
    draw.text((35, 781), "Send a chat", fill="white")
    draw.ellipse((291, 776, 315, 799), outline=buttons, width=3)
    draw.polygon([(329, 777), (359, 775), (348, 801)], outline=buttons, width=3)
    draw.rounded_rectangle((127, 829, 263, 833), radius=2, fill="white")
    path = tmp_path / "shared.jpg"
    picture.save(path, quality=87)
    with Image.open(path) as image:
        _, bottom, _, _ = detect_screenshot_chrome(image, certain=False)
    assert 762 <= picture.height - bottom <= 765


def test_translucent_chat_field_without_an_outline():
    picture = _story().convert("RGBA")
    overlay = Image.new("RGBA", picture.size)
    ImageDraw.Draw(overlay).rounded_rectangle(
        (17, 765, 277, 807),
        radius=21,
        fill=(0, 0, 0, 120),
    )
    image = Image.alpha_composite(picture, overlay).convert("RGB")
    draw = ImageDraw.Draw(image)
    draw.text((35, 781), "Send a chat", fill="white")
    draw.ellipse((291, 776, 315, 799), outline="white", width=3)
    draw.rounded_rectangle((127, 829, 263, 833), radius=2, fill="white")
    bottom = detect_screenshot_chrome(image, certain=False)[1]
    assert 762 <= image.height - bottom <= 765


def test_tab_shaped_photo_details_need_panel_or_home_indicator():
    image = _story()
    draw = ImageDraw.Draw(image)
    _tabs(draw, (39, 117, 195, 273, 351), 779, "white")
    assert detect_screenshot_chrome(image)[1] == 0


@pytest.mark.parametrize("filled", [True, False])
def test_repeated_picture_motif_on_a_darker_band_is_kept(filled):
    image = _story()
    area = (0, 760, image.width, image.height)
    band = image.crop(area)
    image.paste(Image.blend(band, Image.new("RGB", band.size), 0.45), area)
    draw = ImageDraw.Draw(image)
    for x in (39, 117, 195, 273, 351):
        draw.ellipse(
            (x - 9, 779, x + 9, 798), outline="ivory", fill="ivory" if filled else None, width=3
        )
    assert detect_screenshot_chrome(image)[1] == 0


def test_caption_frame_above_home_indicator_keeps_its_words():
    image = _story()
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((17, 765, 277, 807), radius=21, outline="white", width=2)
    draw.text((42, 782), "Back in the mountains", fill="white")
    draw.rounded_rectangle((127, 829, 263, 833), radius=2, fill="white")
    # A framed caption lacks the action buttons belonging to a reply field.
    bottom = detect_screenshot_chrome(image)[1]
    assert 827 <= image.height - bottom <= 829


def test_high_dpi_translucent_bottom_tab_bar_snaps_precisely(tmp_path: Path):
    with Image.open(Path(__file__).parent / "fixtures" / "astronaut.png") as source:
        picture = ImageOps.fit(source.convert("RGB").crop((0, 0, 110, 236)), (1290, 2796))
    picture = picture.point(lambda v: 16 + v * 0.65)
    panel_top = 2530
    box = (0, panel_top, picture.width, picture.height)
    panel = picture.crop(box)
    picture.paste(Image.blend(panel, Image.new("RGB", panel.size, "black"), 0.45), box)
    draw = ImageDraw.Draw(picture)
    for idx, cx in enumerate((129, 387, 645, 903, 1161)):
        y = 2595
        if idx == 0:
            draw.ellipse((cx - 30, y, cx + 30, y + 60), outline="white", width=8)
        elif idx == 1:
            draw.rounded_rectangle((cx - 36, y + 4, cx + 36, y + 64), 14, outline="white", width=8)
        elif idx == 2:
            draw.rectangle((cx - 36, y + 6, cx + 36, y + 64), outline="white", width=8)
            draw.ellipse((cx - 15, y + 20, cx + 15, y + 50), outline="white", width=6)
        elif idx == 3:
            draw.ellipse((cx - 32, y, cx + 32, y + 68), outline="white", width=8)
        else:
            draw.polygon([(cx - 28, y), (cx + 34, y + 34), (cx - 28, y + 68)], outline="white", width=8)
    draw.rounded_rectangle((430, 2746, 860, 2762), 8, fill="white")
    path = tmp_path / "Screenshot-hi-bottom.png"
    picture.save(path)

    crop = detect_crop_levels(path)["balanced"]
    assert crop is not None and crop.chrome == ("bottom",)
    assert abs(crop.bottom - panel_top) <= 1


def test_translucent_android_three_button_nav_cropped_and_repeated_trio_rejected(
    tmp_path: Path,
) -> None:
    y, x = np.indices((2400, 1080))
    rng = np.random.default_rng(29)
    light = 108 + 24 * np.sin(y / 41 + x / 19) + 22 * np.sin(y / 19 - x / 57)
    base = Image.fromarray(
        np.clip((light + rng.normal(0, 18, light.shape))[:, :, None] + [45, 8, -26], 0, 255).astype(
            "uint8"
        )
    )
    panel_top = 2256
    sub = base.crop((0, panel_top, 1080, 2400))
    nav = base.copy()
    nav.paste(Image.blend(sub, Image.new("RGB", sub.size, "black"), 0.50), (0, panel_top))
    dr = ImageDraw.Draw(nav)
    cy = 2328
    dr.polygon([(272, cy - 26), (272, cy + 26), (226, cy)], outline="white", width=7)
    dr.ellipse((514, cy - 26, 566, cy + 26), outline="white", width=7)
    dr.rounded_rectangle((806, cy - 24, 854, cy + 24), 6, outline="white", width=7)
    path = tmp_path / "android_3btn.jpg"
    nav.save(path, quality=88)

    crop = detect_crop_levels(path)["balanced"]
    assert crop is not None and crop.chrome == ("bottom",)
    assert abs(crop.bottom - panel_top) <= 2

    # Three identical circles on the same translucent band stay uncropped.
    decoy = base.copy()
    decoy.paste(Image.blend(sub, Image.new("RGB", sub.size, "black"), 0.50), (0, panel_top))
    dd = ImageDraw.Draw(decoy)
    for cx in (250, 540, 830):
        dd.ellipse((cx - 26, cy - 26, cx + 26, cy + 26), outline="white", width=7)
    dpath = tmp_path / "decoy_3circles.png"
    decoy.save(dpath)
    assert detect_crop_levels(dpath)["balanced"] is None
