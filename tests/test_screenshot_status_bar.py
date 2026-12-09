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


@pytest.mark.parametrize(
    ("label", "battery_colour"),
    [
        ("charging_green", (52, 199, 89)),
        ("low_power_yellow", (255, 204, 0)),
        ("low_battery_red", (255, 59, 48)),
    ],
)
def test_colored_battery_status_bars_are_detected_and_decoy_badges_rejected(
    tmp_path, label, battery_colour
):
    photo = _photo()
    _clock(photo, (255, 255, 255))
    draw = ImageDraw.Draw(photo)
    for i in range(4):
        draw.rectangle((333 + 5 * i, 32 - 2 * i, 335 + 5 * i, 34), fill="white")
    draw.polygon([(352, 22), (370, 22), (361, 33)], fill="white")
    draw.rounded_rectangle((377, 21, 404, 34), 3, fill=battery_colour)
    draw.rectangle((406, 25, 408, 30), fill=(180, 180, 180))
    path = tmp_path / f"Screenshot-{label}.png"
    photo.save(path)

    box = detect_crop_levels(path)["balanced"]
    assert box is not None and box.chrome == ("top",)
    assert 34 < box.top <= 40

    # A coloured rectangle without terminal nub or ascending signal bars stays ignored.
    decoy = _photo()
    _clock(decoy, (255, 255, 255))
    decoy_draw = ImageDraw.Draw(decoy)
    decoy_draw.ellipse((349, 18, 361, 31), fill="white")
    decoy_draw.rectangle((379, 21, 402, 32), fill=battery_colour)
    decoy_path = tmp_path / f"Screenshot-decoy-{label}.png"
    decoy.save(decoy_path)
    assert detect_crop_levels(decoy_path)["balanced"] is None


def test_ios16_percentage_battery_pill_on_wifi_only(tmp_path):
    photo = _photo()
    _clock(photo, (255, 255, 255))
    draw = ImageDraw.Draw(photo)
    draw.polygon([(352, 22), (370, 22), (361, 33)], fill="white")
    draw.rounded_rectangle((377, 21, 404, 34), 3, fill="white")
    draw.text((383, 22), "84", fill=(20, 20, 20))
    draw.rectangle((406, 25, 408, 30), fill=(110, 110, 110))
    path = tmp_path / "Screenshot-ios16.png"
    photo.save(path)

    box = detect_crop_levels(path)["balanced"]
    assert box is not None and box.chrome == ("top",)
    assert 34 < box.top <= 40


@pytest.mark.parametrize("panel", [True, False])
def test_high_dpi_dynamic_island_and_translucent_panel_snap_precisely(tmp_path, panel):
    with Image.open(Path(__file__).parent / "fixtures" / "astronaut.png") as source:
        photo = ImageOps.fit(source.convert("RGB").crop((0, 0, 110, 236)), (1290, 2796))
    photo = photo.point(lambda v: 16 + v * 0.65)
    panel_end = 177
    strip = photo.crop((0, 0, 1290, panel_end))
    if panel:
        strip = Image.blend(strip, Image.new("RGB", strip.size, "black"), 0.45)
    else:
        red, green, blue = strip.split()
        strip = Image.merge("RGB", (green, blue.point(lambda v: v * 0.4), red))
    photo.paste(strip, (0, 0))
    draw = ImageDraw.Draw(photo)
    # Crisp vector-style 9:41 clock at 3x iPhone Pro scale
    draw.rounded_rectangle((100, 56, 126, 80), 8, outline="white", width=7)
    draw.rectangle((119, 64, 126, 98), fill="white")
    draw.rectangle((102, 91, 126, 98), fill="white")
    draw.rectangle((136, 65, 143, 72), fill="white")
    draw.rectangle((136, 83, 143, 90), fill="white")
    draw.rectangle((153, 56, 160, 82), fill="white")
    draw.rectangle((153, 76, 180, 83), fill="white")
    draw.rectangle((170, 56, 177, 98), fill="white")
    draw.rectangle((192, 56, 199, 98), fill="white")
    if panel:
        draw.rounded_rectangle((456, 33, 834, 144), 55, fill="black")
    for i in range(4):
        draw.rectangle((1010 + 16 * i, 96 - 8 * i, 1020 + 16 * i, 104), fill="white")
    draw.polygon([(1085, 64), (1140, 64), (1112, 100)], fill="white")
    draw.rounded_rectangle((1158, 62, 1236, 102), 10, outline="white", width=6)
    draw.rounded_rectangle((1166, 70, 1222, 94), 5, fill="white")
    path = tmp_path / f"Screenshot-hi-{panel}.png"
    photo.save(path)

    box = detect_crop_levels(path)["balanced"]
    assert box is not None and box.chrome == ("top",)
    if panel:
        assert abs(box.top - panel_end) <= 1
    else:
        assert 104 < box.top <= 120


def _textured_canvas(width: int, height: int) -> Image.Image:
    import numpy as np

    y, x = np.indices((height, width))
    rng = np.random.default_rng(21)
    light = 108 + 24 * np.sin(y / 41 + x / 19) + 22 * np.sin(y / 19 - x / 57)
    texture = light + rng.normal(0, 18, light.shape)
    return Image.fromarray(
        np.clip(texture[:, :, None] + [45, 8, -26], 0, 255).astype("uint8")
    )


def _draw_vector_status(draw: ImageDraw.ImageDraw, width: int, x: int, y: int, h: int) -> None:
    s = max(2, round(h * 0.16))
    w = round(h * 0.60)
    draw.rounded_rectangle((x, y, x + w, y + round(h * 0.56)), round(s * 1.1), outline="white", width=s)
    draw.rectangle((x + w - s, y + round(h * 0.2), x + w, y + h), fill="white")
    draw.rectangle((x + s, y + h - s, x + w, y + h), fill="white")
    cx = x + w + round(h * 0.22)
    draw.rectangle((cx, y + round(h * 0.22), cx + s, y + round(h * 0.22) + s), fill="white")
    draw.rectangle((cx, y + round(h * 0.64), cx + s, y + round(h * 0.64) + s), fill="white")
    x4 = cx + s + round(h * 0.22)
    draw.rectangle((x4, y, x4 + s, y + round(h * 0.60)), fill="white")
    draw.rectangle((x4, y + round(h * 0.48), x4 + w, y + round(h * 0.48) + s), fill="white")
    draw.rectangle((x4 + round(w * 0.65), y, x4 + round(w * 0.65) + s, y + h), fill="white")
    x1 = x4 + w + round(h * 0.18)
    draw.rectangle((x1, y, x1 + s, y + h), fill="white")

    sr = max(2, round(h * 0.14))
    bw = round(h * 1.95)
    bx1 = width - round(h * 1.2)
    bx0 = bx1 - bw
    draw.rounded_rectangle((bx0, y, bx1, y + h), max(2, round(h * 0.22)), outline="white", width=sr)
    draw.rounded_rectangle(
        (bx0 + sr + 1, y + sr + 1, bx1 - sr - 4, y + h - sr - 1),
        max(1, round(h * 0.12)),
        fill="white",
    )
    wx1 = bx0 - round(h * 0.45)
    wx0 = wx1 - round(h * 1.2)
    draw.polygon([(wx0, y + round(h * 0.1)), (wx1, y + round(h * 0.1)), ((wx0 + wx1) // 2, y + h)], fill="white")
    sx1 = wx0 - round(h * 0.45)
    bar_w = max(2, round(h * 0.18))
    gap = max(2, round(h * 0.16))
    for i in range(4):
        bx = sx1 - (4 - i) * (bar_w + gap)
        bh = round(h * (0.35 + 0.21 * i))
        draw.rectangle((bx, y + h - bh, bx + bar_w, y + h), fill="white")


def test_ipad_and_landscape_phone_status_and_home_overlays(tmp_path: Path) -> None:
    ipad = _textured_canvas(1668, 2388)
    dr = ImageDraw.Draw(ipad)
    _draw_vector_status(dr, 1668, 44, 18, 28)
    dr.rounded_rectangle((560, 2354, 1108, 2366), 6, fill="white")
    p_ipad = tmp_path / "ipad_shot.png"
    ipad.save(p_ipad)
    box_i = detect_crop_levels(p_ipad)["balanced"]
    assert box_i is not None and box_i.chrome == ("top", "bottom")
    assert 46 <= box_i.top <= 62 and 2344 <= box_i.bottom <= 2356

    lphone = _textured_canvas(2532, 1170)
    dr2 = ImageDraw.Draw(lphone)
    _draw_vector_status(dr2, 2532, 90, 24, 34)
    dr2.rounded_rectangle((966, 1138, 1566, 1152), 7, fill="white")
    p_lp = tmp_path / "landscape_phone.png"
    lphone.save(p_lp)
    box_l = detect_crop_levels(p_lp)["balanced"]
    assert box_l is not None and box_l.chrome == ("top", "bottom")
    assert 58 <= box_l.top <= 74 and 1126 <= box_l.bottom <= 1140


@pytest.mark.parametrize(
    ("label", "pill_colour"),
    [("recording_red", (255, 59, 48)), ("call_green", (52, 199, 89))],
)
def test_colored_status_pills_behind_clock_detected_and_decoy_rejected(
    tmp_path: Path, label: str, pill_colour: tuple[int, int, int]
) -> None:
    img = _textured_canvas(1290, 2796)
    dr = ImageDraw.Draw(img)
    dr.rounded_rectangle((74, 44, 244, 112), 34, fill=pill_colour)
    _draw_vector_status(dr, 1290, 100, 56, 42)
    path = tmp_path / f"Screenshot-{label}.jpg"
    img.save(path, quality=85)
    box = detect_crop_levels(path)["balanced"]
    assert box is not None and box.chrome == ("top",)
    assert 112 <= box.top <= 130

    # Solid coloured pill without a clock inside stays rejected.
    decoy = _textured_canvas(1290, 2796)
    dd = ImageDraw.Draw(decoy)
    dd.rounded_rectangle((74, 44, 244, 112), 34, fill=pill_colour)
    # Right icons only, no clock
    _draw_vector_status(dd, 1290, 100, 56, 42)
    dd.rounded_rectangle((74, 44, 244, 112), 34, fill=pill_colour)
    dpath = tmp_path / f"Screenshot-decoy-{label}.png"
    decoy.save(dpath)
    assert detect_crop_levels(dpath)["balanced"] is None
