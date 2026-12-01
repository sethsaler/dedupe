from pathlib import Path

import pytest
from PIL import Image, ImageDraw, ImageOps

from dedupe.borders import detect_crop_levels


def _photo(*, light=False):
    with Image.open(Path(__file__).parent / "fixtures" / "astronaut.png") as source:
        photo = ImageOps.fit(source.convert("RGB").crop((0, 0, 110, 236)), (420, 900))
    # Lift the shadows or dim the highlights as an app does to keep its
    # status icons legible on media. The image extends all the way to the top.
    return photo.point(lambda v: 72 + v * 0.65 if light else 16 + v * 0.65)


def _clock(image, ink, *, x=25, y=17):
    mask = Image.new("L", (48, 16))
    ImageDraw.Draw(mask).text((0, 0), "10:03", fill=255)
    # Start with opaque lettering before resampling the small built-in font.
    glyphs = mask.crop(mask.getbbox()).point(lambda v: 255 if v >= 128 else 0)
    glyphs = glyphs.resize((round(glyphs.width * 16 / glyphs.height), 16), Image.Resampling.NEAREST)
    image.paste(ink, (x, y, x + glyphs.width, y + 16), glyphs)


def _status_icons(image, ink, *, android=False):
    draw = ImageDraw.Draw(image)
    for i in range(4):
        draw.rectangle((333 + 5 * i, 32 - 2 * i, 335 + 5 * i, 34), fill=ink)
    draw.polygon([(352, 22), (370, 22), (361, 33)], fill=ink)
    if android:
        draw.rectangle((383, 19, 387, 21), fill=ink)
        draw.rectangle((380, 22, 390, 35), fill=ink)
    else:
        draw.rounded_rectangle((377, 21, 404, 34), 3, outline=ink, width=2)
        draw.rounded_rectangle((380, 24, 399, 31), 2, fill=ink)


@pytest.mark.parametrize(
    ("name", "android", "light", "clock_x", "island"),
    [
        ("Screenshot-story.png", False, False, 25, True),
        ("download.jpg", True, True, 25, False),
        ("download.png", False, False, 186, False),
    ],
)
def test_clock_and_status_icons_on_edge_to_edge_media(
    tmp_path, name, android, light, clock_x, island
):
    photo = _photo(light=light)
    ink = (0, 0, 0) if light else (255, 255, 255)
    _clock(photo, ink, x=clock_x)
    _status_icons(photo, ink, android=android)
    if island:
        ImageDraw.Draw(photo).rounded_rectangle((164, 10, 256, 40), 15, fill="black")
    path = tmp_path / name
    photo.save(path, quality=88)

    for box in detect_crop_levels(path).values():
        assert box is not None and box.chrome == ("top",)
        last_ink = 40 if island else 35 if android else 34
        assert last_ink < box.top <= last_ink + 6
        assert (box.left, box.right, box.bottom) == (0, 420, 900)


def test_shared_screenshot_clock_corroborates_a_home_indicator(tmp_path):
    photo = _photo()
    ImageDraw.Draw(photo).rounded_rectangle((143, 882, 277, 887), 2, fill="white")
    path = tmp_path / "download.png"
    photo.save(path)
    assert detect_crop_levels(path)["balanced"] is None

    _clock(photo, (255, 255, 255))
    _status_icons(photo, "white")
    photo.save(path)
    crop = detect_crop_levels(path)["balanced"]
    assert crop is not None and crop.chrome == ("top", "bottom")
    assert 34 < crop.top <= 40
    assert 879 <= crop.bottom <= 882


@pytest.mark.parametrize(("panel", "expected"), [(True, 46), (False, 37)])
def test_only_a_matching_translucent_panel_extends_the_status_crop(tmp_path, panel, expected):
    photo = _photo()
    strip = photo.crop((0, 0, photo.width, 46))
    if panel:
        strip = Image.blend(strip, Image.new("RGB", strip.size, "black"), 0.45)
    else:
        # A horizontal change of scene colour below the status glyphs.
        red, green, blue = strip.split()
        strip = Image.merge("RGB", (green, blue.point(lambda v: v * 0.4), red))
    photo.paste(strip, (0, 0))
    _clock(photo, (255, 255, 255))
    _status_icons(photo, "white")
    path = tmp_path / "Screenshot.png"
    photo.save(path)
    box = detect_crop_levels(path)["balanced"]
    assert box is not None and box.top == expected


@pytest.mark.parametrize(
    "decoy",
    [
        "photo",
        "timestamp",
        "solid badge",
        "outlined badge",
        "low timestamp",
        "headline",
        "icons",
    ],
)
def test_phone_shaped_photos_need_a_clock_and_aligned_system_icons(tmp_path, decoy):
    photo = _photo()
    if decoy in ("timestamp", "solid badge", "outlined badge"):
        _clock(photo, (255, 255, 255))
    if decoy in ("solid badge", "outlined badge"):
        draw = ImageDraw.Draw(photo)
        draw.ellipse((349, 18, 361, 31), fill="white")
        draw.rectangle(
            (379, 21, 402, 32),
            outline="white",
            fill="white" if decoy == "solid badge" else None,
        )
    if decoy == "low timestamp":
        _clock(photo, (255, 255, 255), y=50)
        _status_icons(photo, "white")
    if decoy == "headline":
        ImageDraw.Draw(photo).text((25, 18), "LIVE COVERAGE", fill="white")
    if decoy in ("headline", "icons"):
        _status_icons(photo, "white")
    path = tmp_path / "Screenshot.png"
    photo.save(path)
    assert detect_crop_levels(path)["balanced"] is None
