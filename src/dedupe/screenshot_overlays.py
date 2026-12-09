"""Recognize phone controls composited over media in portrait screenshots."""


def _get_cv2():
    """Return cached cv2 module when available, else None."""
    try:
        from .image_detail import _get_cv2 as _shared_cv2

        return _shared_cv2()
    except Exception:
        try:
            import cv2

            return cv2
        except Exception:
            return None


def mask_runs(mask):
    """``(starts, ends)`` of the runs of set columns in a row's mask."""
    import numpy as np

    edges = np.flatnonzero(mask[1:] != mask[:-1]) + 1
    if mask[0]:
        edges = np.concatenate(([0], edges))
    if mask[-1]:
        edges = np.concatenate((edges, [mask.size]))
    return edges[0::2], edges[1::2]


def _overlay_components(mask, min_area: int):
    """Bounding rectangles (exclusive ends) and areas of connected ink in a screen strip."""
    import numpy as np

    if mask.size == 0 or not mask.any():
        return []
    cv2 = _get_cv2()
    if cv2 is not None:
        count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(
            np.ascontiguousarray(mask, dtype=np.uint8), connectivity=8
        )
        if count <= 1:
            return []
        body = stats[1:]
        areas = body[:, 4]
        keep = np.flatnonzero(areas >= min_area)
        if keep.size == 0:
            return []
        kept = body[keep]
        return [
            (int(x), int(y), int(x + w), int(y + h), int(area))
            for x, y, w, h, area in kept.tolist()
        ]
    from scipy import ndimage

    labels, count = ndimage.label(mask, structure=np.ones((3, 3), dtype=bool))
    if not count:
        return []
    areas = np.bincount(labels.ravel())
    return [
        (cols.start, rows.start, cols.stop, rows.stop, int(area))
        for (rows, cols), area in zip(ndimage.find_objects(labels), areas[1:])
        if area >= min_area
    ]


def _horizontal_close(strokes, width: int):
    """1-D horizontal morphological closing over a boolean mask."""
    import numpy as np

    k = max(2, round(width * 0.012))
    cv2 = _get_cv2()
    if cv2 is not None:
        kernel = np.ones((1, k), dtype=np.uint8)
        closed = cv2.morphologyEx(
            np.ascontiguousarray(strokes, dtype=np.uint8), cv2.MORPH_CLOSE, kernel
        )
        return closed.astype(bool)
    from scipy.ndimage import binary_closing

    return binary_closing(strokes, structure=np.ones((1, k)))


def _overlay_clock_rows(mask, marks, max_bottom: int | None = None):
    """Find a compact H:MM or HH:MM clock by its colon and adjacent aligned digits."""
    width = mask.shape[1]
    digits = sorted(
        (x0, y0, x1, y1)
        for x0, y0, x1, y1, area in marks
        if (0.01 * width <= x0 and x1 < 0.32 * width or 0.4 * width < x0 < x1 < 0.6 * width)
        and (max_bottom is None or y1 <= max_bottom)
        and 0.013 * width <= y1 - y0 <= 0.06 * width
        and 0.12 <= (x1 - x0) / (y1 - y0) <= 0.95
        and 0.18 <= area / ((x1 - x0) * (y1 - y0)) <= 0.96
    )
    for i, (left, top, right, bottom) in enumerate(digits):
        height = bottom - top
        # The next two full-height glyphs are the minutes. Only a pair of dots
        # belongs between the hour's last digit and the first minute digit.
        aligned = [
            d
            for d in digits[i + 1 :]
            if right < d[0] <= right + 2 * height
            and abs(d[1] - top) <= 0.22 * height
            and abs(d[3] - bottom) <= 0.22 * height
        ]
        if len(aligned) < 2:
            continue
        first, second = aligned[:2]
        gap = first[0] - right
        if not 0.15 * height <= gap <= height or not 0 <= second[0] - first[2] <= 0.5 * height:
            continue
        punctuation = mask[top:bottom, right : first[0]]
        starts, ends = mask_runs(punctuation.any(axis=1))
        if len(starts) != 2 or not 0.27 * height <= starts[1] - starts[0] <= 0.75 * height:
            continue
        dots = [punctuation[a:b].any(axis=0).nonzero()[0] for a, b in zip(starts, ends)]
        if (
            any(d[-1] - d[0] + 1 > 0.35 * height for d in dots)
            or max(ends - starts) > 0.35 * height
        ):
            continue
        if abs(dots[0].mean() - dots[1].mean()) <= max(1, 0.08 * height):
            yield min(top, first[1], second[1]), max(bottom, first[3], second[3])


def _ascending_signal_bars(icons, battery_left, width, height) -> bool:
    bars = sorted(
        (a, t, r, b)
        for a, t, r, b in icons
        if 0 < battery_left - r < 0.16 * width and r - a <= 0.45 * height
    )
    return any(
        first[1] > middle[1] > last[1]
        and max(first[3], middle[3], last[3]) - min(first[3], middle[3], last[3]) <= 2
        and max(middle[0] - first[2], last[0] - middle[2]) <= 0.4 * height
        for first, middle, last in zip(bars, bars[1:], bars[2:])
    )


def _battery_has_cutout_digits(body) -> bool:
    """Detect iOS 16+ percentage digits cut out of a solid battery pill.

    Rejects both a solid badge (nearly 100% filled) and a hollow outlined badge
    (one empty rectangular interior with no vertical ink strokes crossing it).
    """
    h, w = body.shape
    if h < 7 or w < 14:
        return False
    fill = float(body.mean())
    if not 0.45 <= fill <= 0.90:
        return False
    rim = max(1, (h + 2) // 4)
    cols = body.sum(axis=0)
    if min(cols[:rim].max(), cols[-rim:].max()) < 0.63 * h:
        return False
    inner = body[1 : h - 1, 2 : w - 2]
    if inner.size == 0:
        return False
    # Cutout digits alternate ink and background horizontally across the pill's
    # middle rows; a hollow rectangle has only one continuous non-ink span.
    mid = inner[max(0, inner.shape[0] // 4) : max(1, (3 * inner.shape[0] + 3) // 4)]
    transitions = (mid[:, 1:] != mid[:, :-1]).sum(axis=1)
    return bool((transitions >= 3).mean() >= 0.45)


def _battery_has_faint_terminal(
    rgb, x0: int, y0: int, x1: int, y1: int, is_light: bool
) -> bool:
    """Detect a translucent/dimmed battery terminal nub just right of ``x1``."""
    import numpy as np

    if rgb is None:
        return False
    strip_h, strip_w = rgb.shape[:2]
    h = y1 - y0
    left = x1
    right = min(strip_w, x1 + max(2, round(0.45 * h)) + 1)
    if right - left < 2:
        return False
    mid_y = (y0 + y1) / 2.0
    band_top = max(0, round(mid_y - 0.30 * h))
    band_bot = min(strip_h, round(mid_y + 0.30 * h) + 1)
    if band_bot - band_top < 2:
        return False
    above = rgb[max(0, y0 - 2) : max(1, y0), left:right]
    below = rgb[min(strip_h - 1, y1) : min(strip_h, y1 + 2), left:right]
    if above.size == 0 or below.size == 0:
        return False
    bg = 0.5 * (above.mean(axis=(0, 1)) + below.mean(axis=(0, 1)))
    nub = rgb[band_top:band_bot, left:right].astype(np.float32)
    diff = (nub - bg).mean(axis=2)
    signed = diff if is_light else -diff
    # A compact nub contrasts cleanly with the strip immediately above/below it.
    peak_cols = signed.max(axis=0)
    col_span = int((peak_cols >= 28.0).sum())
    return 1 <= col_span <= max(2, round(0.42 * h)) and float(signed.max()) >= 36.0


def _status_icons_end(
    mask,
    marks,
    clock_top: int,
    clock_bottom: int,
    *,
    rgb=None,
    is_light: bool = True,
) -> int:
    """Bottom of a battery and nearby aligned connectivity icons at the right margin."""
    width = mask.shape[1]
    height = clock_bottom - clock_top
    icons = [
        (x0, y0, x1, y1)
        for x0, y0, x1, y1, _ in marks
        if 0.68 * width <= x0
        and x1 <= 0.995 * width
        and clock_top - 0.35 * height <= y0 < y1 <= clock_bottom + 0.5 * height
        and 0.22 * height <= y1 - y0 <= 1.35 * height
    ]
    for x0, y0, x1, y1 in sorted(icons, key=lambda box: box[2], reverse=True):
        w, h = x1 - x0, y1 - y0
        if x1 < 0.85 * width or w > 0.085 * width or h < 0.4 * height:
            continue
        # A horizontal battery (or its solid charge level). A vertical Android
        # battery instead has a raised terminal above its straight-sided body.
        body = mask[y0:y1, x0:x1]
        if 1.55 <= w / h <= 4.4:
            rows = body.sum(axis=1)
            rim = max(1, (h + 2) // 3)
            if min(rows[:rim].max(), rows[-rim:].max()) < 0.63 * w:
                continue
            # Both a solid badge and its outline can look like a battery. Look
            # for the separate charge level or terminal, cutout percentage
            # digits (iOS 16+), a faint translucent terminal nub, or ascending
            # signal bars when compression has erased the finer battery detail.
            charge = any(
                x0 < a < r < x1
                and y0 < t < b < y1
                and r - a >= 0.2 * w
                and b - t >= 0.35 * h
                and area >= 0.85 * (r - a) * (b - t)
                for a, t, r, b, area in marks
            )
            terminal = any(
                0 <= a - x1 <= 0.22 * h
                and 0 < r - a <= 0.42 * h
                and y0 < t < b < y1
                and 0.3 * h <= b - t <= 0.65 * h
                and abs((t + b) - (y0 + y1)) <= 0.28 * h
                for a, t, r, b, _ in marks
            )
            if not (
                charge
                or terminal
                or _ascending_signal_bars(icons, x0, width, height)
                or _battery_has_cutout_digits(body)
                or _battery_has_faint_terminal(rgb, x0, y0, x1, y1, is_light)
            ):
                continue
        elif 0.4 <= w / h <= 0.85:
            rows = body.sum(axis=1)
            if rows[0] > 0.7 * w or (rows >= w - 1).mean() < 0.55:
                continue
        else:
            continue
        neighbours = [
            b for a, _, r, b in icons if 0 < x0 - r <= 0.12 * width and r - a <= 1.9 * height
        ]
        if neighbours:
            # Some re-saved batteries keep their charge level and only tiny
            # pieces of the outline. Include those pieces around the charge.
            rim = max(2, round(0.28 * height))
            fragments = [
                b
                for a, t, r, b, _ in marks
                if x0 - rim <= a < r <= x1 + rim and y0 - rim <= t < b <= y1 + rim
            ]
            return max(y1, *neighbours, *fragments)
    return 0


def _colored_battery_icons_end(
    rgb, neutral_marks, clock_top: int, clock_bottom: int, *, is_light: bool
) -> int:
    """Match a charging (green), low-power (yellow), or low-battery (red) icon beside neutral icons."""
    import numpy as np

    width = rgb.shape[1]
    height = clock_bottom - clock_top
    icons = [
        (x0, y0, x1, y1)
        for x0, y0, x1, y1, _ in neutral_marks
        if 0.68 * width <= x0
        and x1 <= 0.995 * width
        and clock_top - 0.35 * height <= y0 < y1 <= clock_bottom + 0.5 * height
        and 0.22 * height <= y1 - y0 <= 1.35 * height
    ]
    if not icons:
        return 0
    x_start = int(0.80 * width)
    y_start = max(0, int(clock_top - 0.35 * height))
    y_stop = min(rgb.shape[0], int(clock_bottom + 0.5 * height) + 1)
    if y_stop <= y_start or x_start >= width:
        return 0
    roi = rgb[y_start:y_stop, x_start:].astype(np.int16)
    r_ch, g_ch, b_ch = roi[:, :, 0], roi[:, :, 1], roi[:, :, 2]
    color_masks = (
        # Green charging battery (iOS #34C759 / Android green)
        (g_ch >= 140) & (g_ch - r_ch >= 45) & (g_ch - b_ch >= 45),
        # Yellow low-power mode battery (iOS #FFCC00)
        (r_ch >= 185) & (g_ch >= 145) & (b_ch <= 105) & (r_ch - b_ch >= 95) & (g_ch - b_ch >= 65),
        # Red low battery (iOS #FF3B30 / Android red)
        (r_ch >= 185) & (g_ch <= 115) & (b_ch <= 115) & (r_ch - np.maximum(g_ch, b_ch) >= 85),
    )
    for cmask in color_masks:
        if int(cmask.sum()) < 16:
            continue
        for cx0, cy0, cx1, cy1, area in _overlay_components(cmask, 8):
            x0, y0, x1, y1 = cx0 + x_start, cy0 + y_start, cx1 + x_start, cy1 + y_start
            w, h = x1 - x0, y1 - y0
            if x1 < 0.85 * width or w > 0.085 * width or h < 0.4 * height:
                continue
            if not 1.55 <= w / h <= 4.4:
                continue
            body = cmask[cy0:cy1, cx0:cx1]
            rows = body.sum(axis=1)
            rim = max(1, (h + 2) // 3)
            if min(rows[:rim].max(), rows[-rim:].max()) < 0.63 * w:
                continue
            if area < 0.45 * w * h:
                continue
            neighbours = [
                b for a, _, r, b in icons if 0 < x0 - r <= 0.12 * width and r - a <= 1.9 * height
            ]
            if not neighbours:
                continue
            terminal = any(
                0 <= a - x1 <= 0.25 * h
                and 0 < r - a <= 0.45 * h
                and y0 < t < b < y1
                and 0.28 * h <= b - t <= 0.68 * h
                and abs((t + b) - (y0 + y1)) <= 0.30 * h
                for a, t, r, b, _ in neutral_marks
            )
            if not (
                terminal
                or _ascending_signal_bars(icons, x0, width, height)
                or _battery_has_cutout_digits(body)
                or _battery_has_faint_terminal(rgb, x0, y0, x1, y1, is_light)
            ):
                continue
            rim_pad = max(2, round(0.28 * height))
            fragments = [
                b
                for a, t, r, b, _ in neutral_marks
                if x0 - rim_pad <= a < r <= x1 + rim_pad and y0 - rim_pad <= t < b <= y1 + rim_pad
            ]
            return max(y1, *neighbours, *fragments)
    return 0


def _overlay_island_end(brightest_channel, clock_top: int, clock_bottom: int) -> int:
    """A centred black Dynamic Island can extend below a confirmed overlaid clock."""
    width = brightest_channel.shape[1]
    clock_mid = (clock_top + clock_bottom) / 2
    min_area = int(width * width * 0.002)
    # Try standard dark mask first, then pure-black fallback when the island sits
    # over a dark photo or translucent black status scrim.
    for threshold in (33, 14):
        dark = brightest_channel <= threshold
        for left, top, right, bottom, area in _overlay_components(dark, min_area):
            w, h = right - left, bottom - top
            if (
                0.14 * width <= w <= 0.36 * width
                and 0.034 * width <= h <= 0.11 * width
                and 0.46 * width <= (left + right) / 2 <= 0.54 * width
                and abs((top + bottom) / 2 - clock_mid) < 0.4 * h
                and 0.72 <= area / (w * h) < 0.98
                and 2.3 <= w / h <= 6.5
                and bottom < dark.shape[0]
            ):
                return bottom
    return 0


def _status_panel_end(rgb, end: int, stop: int | None = None) -> int:
    """Find a ruled end to a translucent black or white panel under confirmed status icons."""
    import numpy as np

    if stop is None:
        stop = min(len(rgb), end + round(0.04 * rgb.shape[1]) + 1)
    else:
        stop = min(len(rgb), stop)
    best_row, best_change = 0, 0.0
    for row in range(max(1, end), stop):
        before, after = rgb[row - 1 : row + 1].astype(np.float32)
        change = (after - before).mean(axis=1)
        if (change >= 9).mean() >= 0.85:
            tint = 0
        elif (change <= -9).mean() >= 0.85:
            tint = 255
        else:
            continue
        # Across varied picture colours the same overlay opacity must explain
        # the jump in all channels. An ordinary colour change in the scene
        # (such as sky meeting water) should end the cut at the glyphs.
        if after.std(axis=0).max() < 12:
            continue
        distance = abs(after.mean(axis=1) - tint)
        opacity = np.median(abs(change) / np.maximum(distance, 1))
        residual = abs(before - (after + opacity * (tint - after))).max(axis=1)
        strength = float(abs(np.median(change)))
        if 0.1 <= opacity <= 0.85 and (residual <= 8).mean() >= 0.85 and strength > best_change:
            best_row, best_change = row, strength
    return best_row


def _overlaid_status_bar(rgb_image) -> int:
    """Remove the clock and system icons drawn directly on portrait phone media."""
    import math

    import numpy as np
    from PIL import Image

    width, height = rgb_image.size
    if width < 240 or height < 1.5 * width:
        return 0
    strip_height = min(round(width * 0.165), round(height * 0.08))
    clock_zone_height = min(round(width * 0.13), round(height * 0.065))
    sample_width = min(640, width)
    scale = sample_width / width
    strip = rgb_image.crop((0, 0, width, strip_height))
    if scale < 1:
        strip = strip.resize((sample_width, round(strip_height * scale)), Image.Resampling.LANCZOS)
    rgb = np.asarray(strip)
    darkest_channel, brightest_channel = rgb.min(axis=2), rgb.max(axis=2)
    max_clock_bottom = round(clock_zone_height * scale)
    # A softer mask also catches grey system ink and thin resampled strokes.
    mask_specs = (
        (darkest_channel >= 222, True),
        (brightest_channel <= 33, False),
        (darkest_channel >= 196, True),
        (brightest_channel <= 59, False),
    )
    for mask, is_light in mask_specs:
        count_on = int(mask.sum())
        if count_on < 20 or count_on > 0.90 * mask.size:
            continue
        marks = _overlay_components(mask, 2)
        for top, bottom in _overlay_clock_rows(mask, marks, max_bottom=max_clock_bottom):
            icons_end = _status_icons_end(
                mask, marks, top, bottom, rgb=rgb, is_light=is_light
            )
            if not icons_end:
                icons_end = _colored_battery_icons_end(
                    rgb, marks, top, bottom, is_light=is_light
                )
            if icons_end:
                # Include the antialiasing around the glyphs, keeping the scene
                # immediately below them when there is no opaque bar boundary.
                end = max(bottom, icons_end, _overlay_island_end(brightest_channel, top, bottom))
                panel = _status_panel_end(rgb, end)
                if scale < 1:
                    if panel:
                        pad = max(4, math.ceil(2.0 / scale))
                        est = round(panel / scale)
                        lo = max(1, est - pad)
                        hi = min(height, est + pad + 1)
                        band = np.asarray(rgb_image.crop((0, lo - 1, width, hi)))
                        refined = _status_panel_end(band, 1, stop=len(band))
                        if refined:
                            return lo - 1 + refined
                        return math.ceil(panel / scale)
                    full_end = math.ceil(end / scale)
                    return full_end + max(2, math.ceil(0.12 * (bottom - top) / scale))
                padded_end = end + max(2, 0.12 * (bottom - top))
                return math.ceil(max(panel, padded_end))
    return 0


def _bottom_toolbar_icons(components, width):
    """Compact, icon-sized shapes in one ink (including outlined icons)."""
    return [
        (left, top, right, bottom)
        for left, top, right, bottom, area in components
        if 0.029 * width <= right - left <= 0.11 * width
        and 0.033 * width <= bottom - top <= 0.10 * width
        and 0.55 <= (right - left) / (bottom - top) <= 1.65
        and area >= 0.10 * (right - left) * (bottom - top)
    ]


def _bottom_reply_field(strokes, components, icons, *, certain, home_top):
    """Recognize a reply capsule by its two long strokes, placeholder, and action icons.

    Read the strokes independently: a thin outline over a bright part of a photo
    merges with that highlight or breaks into several connected components.
    """
    height, width = strokes.shape
    joined = _horizontal_close(strokes, width)
    lines = []
    for y, row in enumerate(joined):
        starts, ends = mask_runs(row)
        for x0, x1 in zip(starts, ends):
            if 0.025 * width <= x0 <= 0.23 * width and 0.33 * width <= x1 - x0 <= 0.80 * width:
                lines.append((int(x0), y, int(x1)))
    for index, (x0, top, x1) in enumerate(lines):
        for other_left, bottom, other_right in lines[index + 1 :]:
            tall = bottom - top
            if tall > 0.17 * width:
                break
            if (
                tall < 0.055 * width
                or height - bottom > 0.21 * width
                or abs(other_left - x0) > 0.03 * width
                or abs(other_right - x1) > 0.03 * width
            ):
                continue
            mid = (top + bottom) / 2
            # Rounded caps extend about half a field height past the straight strokes.
            left = max(0, x0 - tall // 2)
            right = min(width, x1 + tall // 2)
            side = strokes[top + tall // 3 : bottom - tall // 3]
            radius = max(2, tall // 5)
            left_side = side[:, max(0, left - radius) : left + radius + 1]
            right_side = side[:, max(0, right - radius) : right + radius + 1]
            if (
                left_side.any(axis=1).mean() < 0.70
                or right_side.any(axis=1).mean() < 0.70
                or side[:, x0:x1].mean() > 0.45
            ):
                continue
            actions = [
                icon
                for icon in icons
                if icon[0] >= right + 0.005 * width
                and abs((icon[1] + icon[3]) / 2 - mid) <= 0.025 * width
            ]
            if not actions or (not certain and home_top is None and len(actions) < 2):
                continue
            letters = sum(
                1
                for lx, ly, rx, ry, _ in components
                if left + radius < lx < left + 0.6 * (right - left)
                and rx < right - radius
                and top + radius < ly < ry < bottom - radius
                and 0.14 * tall <= ry - ly <= 0.60 * tall
                and abs((ly + ry) / 2 - mid) < 0.19 * tall
            )
            # The placeholder may be empty or sit over a highlight. A gesture
            # below the field and two separate buttons beside it confirm the row.
            if letters >= 2 or (home_top is not None and home_top > bottom and len(actions) >= 2):
                return min(top, min(icon[1] for icon in actions))
    return None


def _different_tab_icons(mask, icons):
    """A tab row has different functions and therefore different icon silhouettes."""
    import numpy as np
    from PIL import Image

    shapes = []
    for left, top, right, bottom in icons:
        patch = Image.fromarray(mask[top:bottom, left:right].astype(np.uint8) * 255)
        shape = np.asarray(patch.resize((10, 10), Image.Resampling.BOX), dtype=np.int16)
        if all(np.abs(shape - other).mean() > 32 for other in shapes):
            shapes.append(shape)
            if len(shapes) >= 3:
                return True
    return False


def _bottom_tab_row(icons, mask, anchor):
    """Match app tabs evenly distributed across four or five equal-width slots."""
    width = mask.shape[1]
    for _, top, _, bottom in icons:
        mid = (top + bottom) / 2
        if not 0.005 * width <= anchor - bottom <= 0.17 * width:
            continue
        aligned = [icon for icon in icons if abs((icon[1] + icon[3]) / 2 - mid) < 0.014 * width]
        for slots in (4, 5):
            slot_width = width / slots
            occupied = {}
            for icon in aligned:
                left, y, right, _ = icon
                centre = (left + right) / 2
                slot = int(centre / slot_width)
                if abs(centre - (slot + 0.5) * slot_width) <= 0.04 * width and (
                    slot not in occupied or y < occupied[slot][1]
                ):
                    occupied[slot] = icon
            # A colour avatar can occupy the fifth slot. Repeated lights, rings,
            # or dots on a band can be equally spaced but share one silhouette.
            if len(occupied) >= 4 and _different_tab_icons(mask, occupied.values()):
                return min(icon[1] for icon in occupied.values())
    return None


def _bottom_panel_edge(rgb, control_top):
    """A full-width step in brightness just above the controls marks a tinted toolbar."""
    import numpy as np

    width = rgb.shape[1]
    start = max(0, control_top - round(width * 0.075))
    stop = min(rgb.shape[0], control_top + 2)
    if stop - start < 6:
        return control_top
    tiles = 10
    band = rgb[start:stop, : width // tiles * tiles].mean(axis=2)
    stripes = band.reshape(len(band), tiles, -1).mean(axis=2)
    step = (stripes[2:-1] + stripes[3:] - stripes[:-3] - stripes[1:-2]) / 2
    # At least eight tiles change together in the same direction.
    ordered = np.sort(step, axis=1)
    strength = np.maximum(ordered[:, 2], -ordered[:, -3])
    peak = int(np.argmax(strength))
    return start + peak + 2 if strength[peak] >= 18 else control_top


def _refine_bottom_panel_full_res(rgb_image, est_y: int, pad: int) -> int:
    """Snap a downscaled translucent bottom panel edge to the exact full-res row."""
    import numpy as np

    width, height = rgb_image.size
    lo = max(0, est_y - pad - 2)
    hi = min(height, est_y + pad + 3)
    if hi - lo < 6:
        return est_y
    band = np.asarray(rgb_image.crop((0, lo, width, hi)), dtype=np.float32)
    tiles = 10
    usable_w = (width // tiles) * tiles
    if usable_w < tiles:
        return est_y
    stripes = band[:, :usable_w].mean(axis=2).reshape(len(band), tiles, -1).mean(axis=2)
    # Single-row step across >=8 of 10 tiles snaps precisely to the panel boundary.
    step1 = stripes[1:] - stripes[:-1]
    ordered1 = np.sort(step1, axis=1)
    strength1 = np.maximum(ordered1[:, 2], -ordered1[:, -3])
    peak1 = int(np.argmax(strength1))
    if strength1[peak1] >= 14.0:
        return lo + peak1 + 1
    step2 = (stripes[2:-1] + stripes[3:] - stripes[:-3] - stripes[1:-2]) / 2
    ordered2 = np.sort(step2, axis=1)
    strength2 = np.maximum(ordered2[:, 2], -ordered2[:, -3])
    peak2 = int(np.argmax(strength2))
    if strength2[peak2] >= 18.0:
        return lo + peak2 + 2
    return est_y


def _tinted_reply_edges(rgb):
    """Edges of a translucent fill, smoothing along each edge to average picture grain."""
    import numpy as np

    brightness = rgb.mean(axis=2, dtype=np.float32)
    cv2 = _get_cv2()
    if cv2 is not None:
        # Match uniform_filter sizes (2, 7) and (7, 2) without importing scipy.
        h7 = cv2.boxFilter(brightness, cv2.CV_32F, (7, 1), borderType=cv2.BORDER_REFLECT)
        across = np.empty_like(brightness)
        across[0] = h7[0]
        across[1:] = 0.5 * (h7[:-1] + h7[1:])
        v7 = cv2.boxFilter(brightness, cv2.CV_32F, (1, 7), borderType=cv2.BORDER_REFLECT)
        down = np.empty_like(brightness)
        down[:, 0] = v7[:, 0]
        down[:, 1:] = 0.5 * (v7[:, :-1] + v7[:, 1:])
    else:
        from scipy.ndimage import uniform_filter

        across = uniform_filter(brightness, size=(2, 7))
        down = uniform_filter(brightness, size=(7, 2))
    edges = np.zeros(brightness.shape, dtype=bool)
    edges[1:-1] = np.abs(across[2:] - across[:-2]) >= 15
    edges[:, 1:-1] |= np.abs(down[:, 2:] - down[:, :-2]) >= 15
    return edges


def _bottom_controls_boundary(rgb, strokes, components, *, certain, home_top):
    rows, columns = strokes.shape
    icons = _bottom_toolbar_icons(components, columns)
    actions = [icon for icon in icons if icon[0] >= 0.45 * columns]
    boundaries: list[tuple[int, bool]] = []
    if actions:
        field = _bottom_reply_field(
            strokes, components, actions, certain=certain, home_top=home_top
        )
        if field is None and (home_top is not None or len(actions) >= 2):
            field = _bottom_reply_field(
                _tinted_reply_edges(rgb),
                components,
                actions,
                certain=certain,
                home_top=home_top,
            )
        if field is not None:
            edge = _bottom_panel_edge(rgb, field)
            boundaries.append((edge, edge < field))
    tabs = _bottom_tab_row(icons, strokes, rows if home_top is None else home_top)
    if tabs is not None:
        edge = _bottom_panel_edge(rgb, tabs)
        # A repeated motif on a photo can also land in evenly spaced slots.
        # Require a toolbar boundary or the independent home indicator.
        if home_top is not None or edge < tabs - 2:
            boundaries.append((edge, edge < tabs))
    return min(boundaries, key=lambda item: item[0], default=None)


def _phone_bottom_overlay(rgb_image, *, certain: bool, known_bottom: int) -> int:
    """Rows through a home indicator and app controls composited over portrait media."""
    import math

    import numpy as np
    from PIL import Image

    width, height = rgb_image.size
    if height < 1.3 * width or width < 160:
        return 0
    # Work in phone layout units. Only the bottom of the full-resolution screenshot
    # is needed, and icon aspect ratios and stroke widths must stay intact.
    region_height = min(round(0.15 * height), round(0.36 * width))
    if known_bottom >= region_height:
        return known_bottom
    strip = rgb_image.crop((0, height - region_height, width, height))
    columns = min(400, width)
    rows = round(region_height * columns / width)
    rgb = np.asarray(strip.resize((columns, rows), Image.Resampling.BILINEAR))
    low, high = rgb.min(axis=2), rgb.max(axis=2)
    inks = (low >= 210, high <= 46)
    min_area = max(3, round(columns * 0.012))
    shapes = [_overlay_components(ink, min_area) for ink in inks]

    home_top = None
    for components in shapes:
        for left, top, right, bottom, area in components:
            length, thick = right - left, bottom - top
            if (
                0.20 * columns <= length <= 0.40 * columns
                and max(2, 0.006 * columns) <= thick <= 0.019 * columns
                and abs((left + right) / 2 - columns / 2) <= 0.012 * columns
                and 0.008 * columns <= rows - bottom <= 0.05 * columns
                and area >= 0.69 * length * thick
            ):
                home_top = top
                break

    boundaries: list[tuple[int, bool]] = []
    masks = (low >= 184, high <= 70)
    for strokes, components in zip(masks, shapes):
        cut = _bottom_controls_boundary(
            rgb, strokes, components, certain=certain, home_top=home_top
        )
        if cut is not None:
            boundaries.append(cut)
    if not boundaries and home_top is not None:
        # In a shared JPEG, thin antialiased buttons can be grey and fragmented
        # even when the thicker home indicator is clear. Rejoin their faded strokes.
        for strokes in masks:
            components = _overlay_components(strokes, min_area)
            cut = _bottom_controls_boundary(
                rgb,
                strokes,
                components,
                certain=certain,
                home_top=home_top,
            )
            if cut is not None:
                boundaries.append(cut)
    if boundaries:
        edge, is_panel = min(boundaries, key=lambda item: item[0])
    elif home_top is not None and certain:
        edge, is_panel = home_top, False
    else:
        return 0
    if rows < region_height:
        scale_y = region_height / rows
        est_y = height - region_height + round(edge * scale_y)
        if is_panel:
            pad = max(6, math.ceil(2.5 * scale_y))
            refined_y = _refine_bottom_panel_full_res(rgb_image, est_y, pad)
            return min(region_height, max(0, height - refined_y))
        # Tight full-res antialiasing margin rather than a full downscaled row.
        return min(region_height, max(0, height - est_y + max(2, math.ceil(0.6 * scale_y))))
    # Include the antialiased outline; over a continuous photo the cut is kept tight.
    return min(region_height, round((rows - edge + 1) * region_height / rows))


def extend_phone_chrome(rgb_image, top: int, bottom: int, *, certain: bool) -> tuple[int, int]:
    """Extend flat bar crops to confirmed phone controls drawn over the picture."""
    if not top:
        top = _overlaid_status_bar(rgb_image)
        # A clock and battery corroborate a lone home indicator even when
        # sharing stripped the screenshot's original name and metadata.
        certain = certain or bool(top)
    # A flat gesture bar may sit below a reply field drawn directly on the photo.
    overlay = _phone_bottom_overlay(rgb_image, certain=certain, known_bottom=bottom)
    return top, max(bottom, overlay)
