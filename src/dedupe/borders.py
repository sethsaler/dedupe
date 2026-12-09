"""Border detection and in-place cropping for images and videos.

A scan with border detection enabled looks along each edge of every
croppable image for solid black bars — letterboxing, pillarboxing, scanner
margins, screenshots of videos — and suggests the crop that removes them.
Images get the same for a flat frame of any other colour: a story set on
white, a collage's outer border, a gray or coloured mat.
MP4-family videos get the same treatment on sampled frames: a bar counts
when most sampled frames carry it, and a human guard pulls every suggested
crop back wherever it would cut a detected person.
Images that look like screenshots are also checked for interface at the top
and bottom edges: a phone's status bar (clock, battery, notification icons),
a home indicator or navigation bar, a desktop menu bar or taskbar, and the
rows an app stacks between those and the picture — its header, the row naming
a post's author, a reply field, an action row — along with a gallery's filmstrip
of other photos under the picture and a media viewer's counter or page dots
alone on its black bands.
Applying a suggestion rewrites the file at its original path; the untouched
original goes to the system Trash first, so every crop can be undone.

Crop boxes are expressed in *display orientation* (after the EXIF orientation
tag is applied), which is how thumbnails and the browser show the image. A
cropped file is saved upright with its orientation tag reset.
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.util
import errno
import functools
import inspect
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .models import FileRecord, MediaType
from .parallel import map_parallel
from .screenshot_overlays import extend_phone_chrome, mask_runs
from .similar_image import ensure_heif_registered

# Bump when the detection rules change so cached verdicts are recomputed.
# A user's dismissal under an earlier signature still stands.
BORDER_SIGNATURE = "black-borders-v12"
LEGACY_BORDER_SIGNATURES = frozenset(
    {"black-borders-v1", "black-borders-v2", "black-borders-v3", "black-borders-v4",
     "black-borders-v5", "black-borders-v6", "black-borders-v7", "black-borders-v8",
     "black-borders-v9", "black-borders-v10", "black-borders-v11"}
)
# Cached verdict for a file the user dismissed ("No crop needed").
BORDER_DISMISSED = "dismissed"

# --- crop aggressiveness levels ----------------------------------------------
# Every measurement computes one suggested box per level in a single pass:
# conservative keeps only what the strict detectors (black bars, flat colour
# bars, screenshot interface) prove, balanced adds the guarded aggressive
# pass over black bars (captions, encoder noise), and aggressive loosens
# that pass further — darker-gray and thinner bars, colour bars holding a
# mark — but only where the bar holds nothing and stops at a ruled line,
# still behind the human guard. The
# balanced box keeps living in ``border_crop`` under BORDER_SIGNATURE, so
# verdicts cached before levels existed stay valid; the other two boxes are
# stamped with their own signature, bumped when their rules change.
CROP_LEVELS = ("conservative", "balanced", "aggressive")
DEFAULT_CROP_LEVEL = "balanced"
BORDER_LEVELS_SIGNATURE = "crop-levels-v7"


def validate_crop_level(level: str | None) -> str:
    """``level`` as a known crop aggressiveness level (default balanced)."""
    if level is None:
        return DEFAULT_CROP_LEVEL
    if level not in CROP_LEVELS:
        raise ValueError(
            f"unknown crop aggressiveness {level!r}; choose one of: {', '.join(CROP_LEVELS)}"
        )
    return level

# Formats Pillow can both read and write back without changing the file type.
# RAW and GIF (animation) are deliberately excluded.
CROPPABLE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".avif",
    ".tif",
    ".tiff",
    ".bmp",
    ".heic",
    ".heif",
}
# Video containers ffmpeg can re-encode back into themselves while preserving
# or copying audio tracks.
VIDEO_CROPPABLE_EXTENSIONS = {
    ".mp4",
    ".mov",
    ".m4v",
    ".mkv",
    ".webm",
    ".avi",
    ".mts",
    ".ts",
}

# A bar is black: its level (the median of the outermost line) is at or
# below this luma (0–255). JPEG ringing and sensor noise keep "black" bars a
# few levels above zero.
DARK_LUMA = 28
# A bar is one flat level. A line belongs to the bar only when nearly every
# pixel sits within BAR_TOLERANCE of the bar's level. Dark hair, a shadowed
# limb or a dark backdrop has texture and drifts above the level, so it
# stops the bar instead of being swallowed by it.
BAR_TOLERANCE = 12
BAR_LINE_FRACTION = 0.995
# On a screenshot, a speck — the privacy dot a phone shows over a full-screen
# video — does not end a bar: within BAR_SPECK_ZONE of the height from the top
# or bottom edge, where a phone draws its status bar, a line whose pixels off
# the level all sit within BAR_SPECK_FRACTION of its length is flat too, so
# long as the specks there span no more lines than that. Deeper in, a moon in
# a flat night sky ends the bar, as it does on any photo.
BAR_SPECK_FRACTION = 0.02
BAR_SPECK_ZONE = 0.04
# A JPEG stores colour at half size in blocks of 8, so a dot's ringing can
# reach the 16 lines around it while staying faint enough to leave those
# lines at the bar's level.
BAR_SPECK_RINGING = 16
# A dot's own ink stands off the bar at least this share as far as its
# brightest pixel on the line; the ringing a JPEG leaves beside it is fainter.
BAR_SPECK_INK = 0.25
# A bar ends at a hard edge: within BAR_EDGE_LINES past it, some line must
# be clearly picture, with at least this share of it off the bar's level.
# Black headroom that fades into a dark subject, or a night scene darkening
# toward the frame, changes a few pixels per line instead and is left alone:
# a missed crop costs nothing, a crop through someone's hair does.
BAR_EDGE_LINES = 4
# A JPEG codes pixels in blocks this many rows tall; an edge inside one rings
# into the rows around it.
JPEG_BLOCK = 8
BAR_EDGE_FRACTION = 0.2
# Ignore slivers: a bar must be at least this many pixels and this share of
# the image's dimension along that axis.
MIN_BORDER_PIXELS = 2
MIN_BORDER_FRACTION = 0.004
# The remaining picture must keep at least this share of each dimension;
# otherwise the image is mostly black (a night sky, a dark frame) rather
# than a picture framed by bars.
MIN_CONTENT_FRACTION = 0.2
# First-pass decode size. JPEGs decode at a reduced DCT scale for the quick
# check; only images that show bars are decoded again at full resolution.
SCREEN_MAX_SIDE = 1024

# --- videos -------------------------------------------------------------------
# Frame positions (shares of the duration) sampled for bars. The ends are
# avoided: fades and black intros/outros live there. An edge is suggested at
# the median thickness of the frames that carry it, when a majority do.
VIDEO_SAMPLE_FRACTIONS = (0.08, 0.27, 0.5, 0.73, 0.92)
# Frames carrying a picture needed before any bar is trusted.
VIDEO_MIN_USABLE_FRAMES = 3
# A frame with less than this share of pixels above the black-bar level is a
# fade or a black frame: it says nothing about bars and neither vetoes nor
# supports a crop.
VIDEO_BLACK_FRAME_FRACTION = 0.001
# Cropping a video means re-encoding it; there is no lossless crop. These
# CRF values keep the generation loss small (the original stays in the Trash).
VIDEO_H264_CRF = 18
VIDEO_HEVC_CRF = 22

# --- aggressive bars ----------------------------------------------------------
# The strict detector above is deliberately timid: a bar must be flat to
# 99.5% and end in a hard edge, so caption text burned into a bar, encoder
# noise in the blacks, or a dark-gray bar all defeat it — and real libraries
# are full of those. The aggressive pass measures the same edges with loose
# rules: a line belongs to the bar while most of it sits near the bar's
# level, sparse ink (captions, subtitles, watermarks) inside the bar is
# cropped with it, and no hard edge is required. What keeps this safe is not
# timidity but the human guard below: an aggressive edge never removes a
# detected face or body, and where the guard cannot run (no OpenCV), the
# aggressive pass does not contribute at all.
AGGRESSIVE_DARK_LUMA = 48
AGGRESSIVE_TOLERANCE = 20
# Share of a line that must sit near the bar's level; the rest may be ink.
AGGRESSIVE_LINE_FRACTION = 0.85
# A line at most this near the level is clearly picture and ends the bar;
# lines between the two (a big watermark's rows) are tolerated gaps.
AGGRESSIVE_PICTURE_FRACTION = 0.5
# Consecutive gap lines a bar may jump, as a share of the dimension.
AGGRESSIVE_GAP_FRACTION = 0.02
# The aggressive *level* runs this pass looser still: bars may be a clear
# dark gray, noisier, hold heavier ink, and be jumped across wider gaps,
# and thinner bars surface. The human guard arbitrates it exactly as it
# does the balanced pass; where the guard cannot run, neither contributes.
AGGRESSIVE_LEVEL_DARK_LUMA = 64
AGGRESSIVE_LEVEL_TOLERANCE = 28
AGGRESSIVE_LEVEL_LINE_FRACTION = 0.70
AGGRESSIVE_LEVEL_PICTURE_FRACTION = 0.35
AGGRESSIVE_LEVEL_GAP_FRACTION = 0.04
AGGRESSIVE_LEVEL_MIN_FRACTION = 0.002
# Rules that loose also take a dark beam, a shadowed wall or a night sky for
# a bar: most of each line sits near one dark level there too. What a bar has
# and a picture does not is nothing in it and a ruled line where it stops. The
# aggressive level's bar is therefore read again in blocks, which average
# noise and ringing away: at least AGGRESSIVE_LEVEL_FLAT_BLOCKS of them sit
# within BAR_BLOCK_TOLERANCE of the bar's level, and where the bar ends the
# picture steps off it by BAR_STEP_CONTRAST along at least
# AGGRESSIVE_LEVEL_STRAIGHT_EDGE of the line.
BAR_BLOCK_TOLERANCE = 6
BAR_BLOCKS_ACROSS = 128
BAR_STEP_CONTRAST = 16
AGGRESSIVE_LEVEL_FLAT_BLOCKS = 0.9
AGGRESSIVE_LEVEL_STRAIGHT_EDGE = 0.6

# --- solid-colour bars --------------------------------------------------------
# A picture set on white, gray or any other flat colour — a letterboxed story,
# a collage's outer frame, a scan's margin — is framed just as one on black.
# A colour bar is measured like a strict black bar, on all three channels, but
# must end harder: white walls, blown skies and paper are common in pictures,
# so at least this share of a line within BAR_EDGE_LINES past the bar is off
# its colour. A seamless backdrop behind a head, or a page's margin above a
# line of text, changes less of the line than that and is left alone.
COLOUR_BAR_EDGE_FRACTION = 0.5
# Lines of a colour bar that an edge's ringing may leave short of flat: an
# edge inside a JPEG block rings through the rest of that block.
COLOUR_BAR_RINGING_LINES = 7
# A ringing line may be swallowed into the bar only while almost all of it
# still sits at the bar's level. A thin subject (a mast, a head, a limb)
# standing in the first picture lines covers more than this share's worth
# of off-level pixels, so the advance stops before it instead of cropping
# it away; at most a hairline of ringing is left behind. The human guard
# (which now runs on every candidate) is the backstop for anything thinner.
RINGING_ADVANCE_FRACTION = 0.95
# 4:2:0 chroma subsampling groups two 8-row luma blocks into one 16-row MCU,
# so chroma ringing before a hard picture edge can span up to 15 rows.
JPEG_CHROMA_RINGING_LINES = 15
# A frame's colour stays outside the picture. Where more than this share of
# the rows or columns kept are that colour from end to end, with content on
# both sides of them — the blank lines between a page's paragraphs — it is
# the ground the content sits on, a page's own margin, and trimming it is
# not a crop. A collage's dividers are a line or two and stay well under it;
# a band still standing at the kept part's own edge (the other side of the
# frame, where a mark or a pale picture kept it from being cut) is not
# between anything and does not count.
COLOUR_GROUND_FRACTION = 0.05
# Times the edges are measured again on what the bars found so far leave.
COLOUR_BAR_PASSES = 3
# The aggressive level also takes a colour bar that holds a little ink — a
# watermark, a mute icon, a counter — read loosely like a captioned black bar
# and held to the same two checks: nothing in its blocks, a ruled line at its
# end. It stays out of the balanced level because a caption on white is more
# often the point of the picture (a meme, a quoted post) than one on black.
COLOUR_LOOSE_TOLERANCE = 20


@dataclass(frozen=True)
class _LooseRules:
    """Thresholds for one run of the loose (aggressive) bar pass."""

    dark_luma: int
    tolerance: int
    line_fraction: float
    picture_fraction: float
    gap_fraction: float
    min_fraction: float
    # Share of the bar's blocks at its level, and of the line past its end
    # that steps off it; ``None`` skips the check.
    flat_blocks: float | None = None
    straight_edge: float | None = None
    # When True, straight_edge is only enforced for bars brighter than DARK_LUMA
    # (luma 29..48 dark skies / shadowed ceilings), preserving pure-black
    # night-sky gradients that brighten into the scene below.
    ruled_above_dark_only: bool = False


_BALANCED_LOOSE = _LooseRules(
    dark_luma=AGGRESSIVE_DARK_LUMA,
    tolerance=AGGRESSIVE_TOLERANCE,
    line_fraction=AGGRESSIVE_LINE_FRACTION,
    picture_fraction=AGGRESSIVE_PICTURE_FRACTION,
    gap_fraction=AGGRESSIVE_GAP_FRACTION,
    min_fraction=MIN_BORDER_FRACTION,
    flat_blocks=AGGRESSIVE_LEVEL_FLAT_BLOCKS,
    straight_edge=AGGRESSIVE_LEVEL_STRAIGHT_EDGE,
    ruled_above_dark_only=True,
)
_AGGRESSIVE_LOOSE = _LooseRules(
    dark_luma=AGGRESSIVE_LEVEL_DARK_LUMA,
    tolerance=AGGRESSIVE_LEVEL_TOLERANCE,
    line_fraction=AGGRESSIVE_LEVEL_LINE_FRACTION,
    picture_fraction=AGGRESSIVE_LEVEL_PICTURE_FRACTION,
    gap_fraction=AGGRESSIVE_LEVEL_GAP_FRACTION,
    min_fraction=AGGRESSIVE_LEVEL_MIN_FRACTION,
    flat_blocks=AGGRESSIVE_LEVEL_FLAT_BLOCKS,
    straight_edge=AGGRESSIVE_LEVEL_STRAIGHT_EDGE,
)
_COLOUR_LOOSE = _LooseRules(
    dark_luma=DARK_LUMA,
    tolerance=COLOUR_LOOSE_TOLERANCE,
    line_fraction=AGGRESSIVE_LINE_FRACTION,
    picture_fraction=AGGRESSIVE_PICTURE_FRACTION,
    gap_fraction=AGGRESSIVE_GAP_FRACTION,
    min_fraction=MIN_BORDER_FRACTION,
    flat_blocks=AGGRESSIVE_LEVEL_FLAT_BLOCKS,
    straight_edge=AGGRESSIVE_LEVEL_STRAIGHT_EDGE,
)
# A video edge is suggested when more than this share of pictured frames
# carry it (mixed boxed/full-frame clips: substantial full-frame sections
# such as 40% are never permanently cropped).
VIDEO_MAJORITY = 0.7
# Guard frames are shrunk to this side before detection; the detectors
# downscale internally anyway.
GUARD_MAX_SIDE = 960
# Face boxes grow by these shares of their size before guarding, so hair
# above a forehead and shoulders beside a face are kept too.
GUARD_FACE_EXPAND = (0.35, 0.6, 0.35, 0.35)  # left, top, right, bottom
GUARD_BODY_EXPAND = 0.05
GUARD_PERSON_CONFIDENCE = 0.3

JPEG_SAVE_QUALITY = 95
LOSSY_SAVE_QUALITY = 92

# --- screenshot interface ---------------------------------------------------
# Only images with some sign of being a screenshot are checked for interface
# bars: a screenshot-style name, the "Screenshot" tag iOS writes, the macOS
# screen-capture flag, or a screen-sized frame with no camera behind it.
SCREENSHOT_NAME_PATTERN = re.compile(
    r"screen[ _-]?shot|screen[ _-]?capture|screencap|bildschirmfoto"
    r"|captura de pantalla|capture d.?[ée]cran|clean[ _-]?shot|shottr",
    re.IGNORECASE,
)
IOS_SCREENSHOT_NAME_PATTERN = re.compile(r"^IMG_[A-Za-z0-9]+\.png$", re.IGNORECASE)
PHONE_SCREEN_WIDTHS = frozenset(
    {640, 720, 750, 828, 840, 960, 1008, 1080, 1125, 1170, 1179, 1206, 1220, 1240,
     1242, 1260, 1284, 1290, 1320, 1344, 1440}
)
IPAD_SHORT_SIDES = frozenset({768, 1488, 1536, 1620, 1640, 1668, 2048, 2064})
DESKTOP_SCREEN_WIDTHS = frozenset(
    {1280, 1366, 1440, 1470, 1512, 1536, 1600, 1680, 1710, 1728, 1920, 2048, 2560,
     2880, 2940, 3024, 3072, 3360, 3440, 3456, 3840, 5120}
)
SCREEN_CAPTURE_XATTR = "com.apple.metadata:kMDItemIsScreenCapture"
CHROME_ALL_EDGES = ("top", "bottom", "left", "right")
# Interface is read row by row, sorting each row by the colours it holds.
# Pixels within this per-channel distance of a colour count as that colour.
CHROME_TOLERANCE = 14
# The outermost row is mostly one colour: the bar's background. Glyphs that
# an earlier crop clipped may touch the edge, so the row need not be clean.
CHROME_EDGE_FLAT = 0.6
# A row holds something when at least this share of it is off the background.
CHROME_INK_FRACTION = 0.003
# A row of one colour: background, a hairline, a band of another colour.
CHROME_ONE_COLOUR = 0.97
# Interface rows hold a few flat colours — background, ink, a pill, a tinted
# badge — plus the anti-aliased pixels between them. A row with less of
# itself on three colours than this is picture.
CHROME_PLAIN = 0.8
# Glyph ink stands at least this far from its background.
CHROME_CONTRAST = 40
# Glyphs are narrow: no run of ink in a glyph row is longer than this share
# of the width. A longer run is a pill, a button, a field, or picture.
CHROME_GLYPH_RUN = 0.12
# A pill — an active call's green capsule beside the clock, a button's
# background — runs wider than a glyph but within this share of the width.
CHROME_PILL_RUN = 0.2
# Two inks of like weight on a row — a white clock beside a green pill — pull
# the median of the ink to a colour that is neither; the peel settles on the
# ink within this distance of it.
CHROME_PEEL_REACH = 64
CHROME_BAR_RUNS = 4  # glyphs across a bar's row; two corners or three knobs are fewer
# Bars begin after a blank margin (share of height); shapes cut by the edge
# — rounded corners, drawer knobs — do not, and need a glyph more to count.
CHROME_BAR_MARGIN = 0.008
# The letters of a word stand within this share of the width of each other,
# and none is wider than this share (an avatar is).
CHROME_LETTER_GAP = 0.012
CHROME_LETTER_WIDTH = 0.04
# Page dots — the marks under a carousel — stand within this share of the
# height, their row within this share of the width at the centre, and no dot
# wider than this share.
CHROME_DOTS_ROWS = 0.015
CHROME_DOTS_WIDTH = 0.2
CHROME_DOT_WIDTH = 0.03
# One page dot — the current page — differs from the rest by more than this
# (0–255, in any channel), and the rest agree within half of it.
CHROME_DOT_MARK = 48
# A row of icons or buttons is at least this share of the height tall; a
# shorter row of marks holding no word is a picture's birds or boats.
CHROME_GLYPH_ROWS = 0.008
# A row of several glyphs — icons, buttons — reaches across at least this
# share of the width; a few marks close together are a picture's birds.
CHROME_GLYPH_SPREAD = 0.3
# A line of text content spans the width in many short, closely spaced runs;
# an action row's icons and counts sit far apart.
CHROME_TEXT_RUNS = 24
CHROME_TEXT_EXTENT = 0.7
CHROME_TEXT_COVERAGE = 0.75
# A caption or headline covers at least this share of its rows with ink.
CHROME_DENSE_INK = 0.3
# The picture begins where at least this share of the height is busy rows.
CHROME_BUSY_ROWS = 0.004
# How far past the cut limit the detector reads to tell a picture from more
# interface (share of height).
CHROME_LOOKAHEAD = 0.1
# A post's paragraphs are written in one ink: the fainter stands off the band
# at least this share as far as the other, where an app's greyed-out date or
# time under the post's words does not.
CHROME_ONE_INK = 0.85
# A timeline post sets its picture in the words' column: its side within this
# share of the width of where the name and words begin.
CHROME_COLUMN_ALIGN = 0.02
# A gallery's filmstrip — thumbnails of the photos around the one shown, in a
# row under it — reaches at most this share of the height in from where it
# starts to the picture, and holds at least CHROME_STRIP_TILES thumbnails,
# each within CHROME_STRIP_TILE of the width. Its band may darken toward the
# edge, so it is followed row by row within CHROME_STRIP_DRIFT of the row before.
CHROME_STRIP_ROWS = 0.1
CHROME_STRIP_TILES = 4
CHROME_STRIP_TILE = (0.02, 0.15)
CHROME_STRIP_DRIFT = 2 * CHROME_TOLERANCE
# A media viewer's counter ("3 / 20") is no wider than this share of the width.
CHROME_COUNTER_WIDTH = 0.25
CHROME_MIN_FRACTION = 0.012
CHROME_SAMPLE_COLUMNS = 720


@dataclass(frozen=True)
class ChromeEdge:
    """How far interface may reach in from one edge (shares of height)."""

    max_fraction: float
    # The first glyphs sit this close to the edge (a clock, a nav pill).
    first_ink_max: float
    # Interface elements are short: a cluster of rows is at most this tall
    # unless it is text, and a longer run of wide two-toned rows is picture.
    cluster_max: float
    # A home indicator — a centred pill — lives at this edge.
    pill: bool
    # A carousel's page dots sit under the picture, so only at this edge.
    dots: bool
    # A gallery's filmstrip of other photos sits under the picture too.
    strip: bool


# Status bar or menu bar, then an app's header and the row naming a post's author.
CHROME_TOP = ChromeEdge(
    max_fraction=0.22, first_ink_max=0.07, cluster_max=0.045, pill=False, dots=False,
    strip=False,
)
# Home indicator, navigation buttons, tab bar, taskbar, reply field, action
# row, a gallery's filmstrip.
CHROME_BOTTOM = ChromeEdge(
    max_fraction=0.30, first_ink_max=0.06, cluster_max=0.08, pill=True, dots=True,
    strip=True,
)


@dataclass(frozen=True)
class CropBox:
    """A crop rectangle in display orientation: ``[left, right) × [top, bottom)``."""

    left: int
    top: int
    right: int
    bottom: int
    # Full display-oriented image size the box was measured against.
    width: int
    height: int
    # Edges ("top", "bottom", "left", "right") whose crop removes screenshot
    # interface rather than black bars.
    chrome: tuple[str, ...] = ()
    # Structured detector provenance tags (e.g. "black_bar", "colour_bar",
    # "blurred_bar", "chrome", "human_guarded"), excluded from value equality.
    provenance: tuple[str, ...] = field(default=(), compare=False)

    @property
    def crop_width(self) -> int:
        return self.right - self.left

    @property
    def crop_height(self) -> int:
        return self.bottom - self.top

    @property
    def removed_fraction(self) -> float:
        total = self.width * self.height
        if total <= 0:
            return 0.0
        return 1.0 - (self.crop_width * self.crop_height) / total

    def encode(self) -> str:
        parts = [
            str(value)
            for value in (self.left, self.top, self.right, self.bottom, self.width, self.height)
        ]
        if self.chrome or self.provenance:
            parts.append("+".join(self.chrome))
        if self.provenance:
            parts.append("+".join(self.provenance))
        return ",".join(parts)

    @classmethod
    def decode(cls, value: str | None) -> CropBox | None:
        if not value or value == BORDER_DISMISSED:
            return None
        parts = value.split(",")
        chrome: tuple[str, ...] = ()
        provenance: tuple[str, ...] = ()
        if len(parts) == 8:
            provenance = tuple(tag for tag in parts.pop().split("+") if tag)
            chrome = tuple(edge for edge in parts.pop().split("+") if edge in CHROME_ALL_EDGES)
        elif len(parts) == 7:
            chrome = tuple(edge for edge in parts.pop().split("+") if edge in CHROME_ALL_EDGES)
        try:
            left, top, right, bottom, width, height = (int(part) for part in parts)
        except ValueError:
            return None
        box = cls(left, top, right, bottom, width, height, chrome, provenance)
        return box if box.is_valid() else None

    def is_valid(self) -> bool:
        return (
            0 <= self.left < self.right <= self.width
            and 0 <= self.top < self.bottom <= self.height
            and (self.left, self.top, self.right, self.bottom) != (0, 0, self.width, self.height)
        )

    def to_dict(self) -> dict:
        kind = next((p for p in self.provenance if p != "human_guarded"), None)
        if kind is None:
            kind = (
                self.provenance[0]
                if self.provenance
                else ("chrome" if self.chrome else "black_bar")
            )
        return {
            "left": self.left,
            "top": self.top,
            "right": self.right,
            "bottom": self.bottom,
            "width": self.width,
            "height": self.height,
            "crop_width": self.crop_width,
            "crop_height": self.crop_height,
            "removed_fraction": round(self.removed_fraction, 4),
            "chrome": list(self.chrome),
            "kind": kind,
            "provenance": list(self.provenance),
        }


def is_croppable(record: FileRecord) -> bool:
    suffix = Path(record.path).suffix.lower()
    return (
        record.media_type == MediaType.IMAGE and suffix in CROPPABLE_EXTENSIONS
    ) or (
        record.media_type == MediaType.VIDEO and suffix in VIDEO_CROPPABLE_EXTENSIONS
    )


def suggested_crop(
    record: FileRecord, level: str = DEFAULT_CROP_LEVEL
) -> CropBox | None:
    """The record's crop suggestion at ``level``, or ``None``.

    ``None`` covers no suggestion at that level, a dismissal (which covers
    every level), and a stale or never-measured verdict. The balanced box
    is valid under ``BORDER_SIGNATURE`` alone, so records cached before
    levels existed still answer it; the other levels need the levels
    signature.
    """
    level = validate_crop_level(level)
    if record.border_crop == BORDER_DISMISSED:
        return None
    if level == "balanced":
        if record.border_signature != BORDER_SIGNATURE:
            return None
        return CropBox.decode(record.border_crop)
    if record.border_levels_signature != BORDER_LEVELS_SIGNATURE:
        return None
    encoded = (
        record.border_crop_conservative
        if level == "conservative"
        else record.border_crop_aggressive
    )
    return CropBox.decode(encoded)


def adjust_crop_box(suggestion: CropBox, edges, *, video: bool = False) -> CropBox:
    """Validate a user-moved crop zone against ``suggestion``'s frame.

    ``edges`` is the JSON shape the browser sends: integer ``left``/``top``/
    ``right``/``bottom`` in the same display-orientation pixels the
    suggestion was measured in. The frame size always comes from the
    suggestion, never from the request, so a moved zone cannot smuggle in a
    different image size. Video zones snap outward to the even offsets and
    dimensions 4:2:0 re-encoding requires, cutting a pixel more only where
    the frame edge leaves no room to grow. Raises ``TypeError`` for a
    malformed box and ``ValueError`` for one that is not a real crop of the
    frame, both with user-readable messages.
    """
    if not isinstance(edges, dict):
        raise TypeError("crop box must name its left, top, right and bottom edges")
    values: dict[str, int] = {}
    for name in ("left", "top", "right", "bottom"):
        value = edges.get(name)
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"crop box {name} edge must be a whole number of pixels")
        values[name] = value
    left, top = values["left"], values["top"]
    right, bottom = values["right"], values["bottom"]
    if (left, top, right, bottom) == (0, 0, suggestion.width, suggestion.height):
        raise ValueError("the crop zone covers the whole picture; skip instead")
    if video:
        # Grow outward to even dimensions where the frame allows, so the
        # snap never shaves a picture pixel from the user's box; only a box
        # already spanning the full odd dimension can be forced inward.
        left -= left % 2
        top -= top % 2
        if (right - left) % 2:
            if right < suggestion.width:
                right += 1
            elif left > 0:
                left -= 1
            else:
                right -= 1
        if (bottom - top) % 2:
            if bottom < suggestion.height:
                bottom += 1
            elif top > 0:
                top -= 1
            else:
                bottom -= 1
    chrome = tuple(
        edge
        for edge in suggestion.chrome
        if (edge == "top" and top > 0)
        or (edge == "bottom" and bottom < suggestion.height)
        or (edge == "left" and left > 0)
        or (edge == "right" and right < suggestion.width)
    )
    box = CropBox(
        left,
        top,
        right,
        bottom,
        suggestion.width,
        suggestion.height,
        chrome,
        suggestion.provenance,
    )
    if not box.is_valid():
        raise ValueError("the crop zone must sit inside the picture and keep some of it")
    return box


def _register_heif() -> None:
    ensure_heif_registered()


def _scale_integer_luma(image):
    """Scale a 16-bit (``I;16*``) or 32-bit (``I``) integer grayscale image cleanly to ``uint8``."""
    import numpy as np

    array = np.asarray(image, dtype=np.float32)
    if array.min() < 0:
        array = np.clip(array, 0.0, None)
    if image.mode.startswith("I;16"):
        return np.clip(array * (255.0 / 65535.0), 0.0, 255.0).astype(np.uint8)
    peak = float(array.max())
    if peak <= 255.0:
        return array.astype(np.uint8)
    denom = max(65535.0, peak)
    return np.clip(array * (255.0 / denom), 0.0, 255.0).astype(np.uint8)


def _luma(image):
    """Grayscale numpy array with transparency composited onto white.

    Transparent margins are not black bars; flattening onto white keeps
    them from reading as dark pixels.
    """
    import numpy as np
    from PIL import Image

    has_alpha = image.mode in ("RGBA", "LA", "PA") or (
        image.mode == "P" and "transparency" in image.info
    )
    if has_alpha:
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        image = background
    if image.mode in ("I;16", "I;16B", "I;16L", "I"):
        return _scale_integer_luma(image)
    return np.asarray(image.convert("L"))


def _rgb_to_luma(rgb):
    """Fast BT.601 uint8 grayscale from an (H, W, 3) uint8 RGB array."""
    import numpy as np

    if rgb.ndim == 2:
        return rgb
    from .image_detail import _get_cv2

    cv2 = _get_cv2()
    if cv2 is not None and rgb.dtype == np.uint8:
        return cv2.cvtColor(np.ascontiguousarray(rgb), cv2.COLOR_RGB2GRAY)
    r = rgb[:, :, 0].astype(np.uint16)
    g = rgb[:, :, 1].astype(np.uint16)
    b = rgb[:, :, 2].astype(np.uint16)
    return ((r * 299 + g * 587 + b * 114 + 500) // 1000).astype(np.uint8)


def _fast_median_1d(arr) -> float:
    """Fast exact median for a 1-D array without np.median ureduce/isnan overhead."""
    import numpy as np

    n = arr.shape[0]
    if n == 0:
        return 0.0
    mid = n >> 1
    if n & 1:
        part = np.partition(arr, mid)
        return float(part[mid])
    part = np.partition(arr, (mid - 1, mid))
    return 0.5 * (float(part[mid - 1]) + float(part[mid]))


def _fast_median_rgb(row):
    """Fast exact per-channel median for a (W, 3) RGB row, returning float64[3]."""
    import numpy as np

    n = row.shape[0]
    if n == 0:
        return np.zeros(3, dtype=np.float64)
    mid = n >> 1
    if n & 1:
        part = np.partition(row, mid, axis=0)
        return part[mid].astype(np.float64)
    part = np.partition(row, (mid - 1, mid), axis=0)
    return 0.5 * (part[mid - 1].astype(np.float64) + part[mid].astype(np.float64))


def _luma_near_mask(chunk, level: float, tol: int):
    """Boolean mask for ``|chunk - level| <= tol`` without int16 copy for uint8."""
    import numpy as np

    if chunk.dtype == np.uint8:
        lo = math.ceil(level - tol)
        hi = math.floor(level + tol)
        if lo <= 0:
            return chunk <= hi if hi < 255 else np.ones(chunk.shape, dtype=bool)
        if hi >= 255:
            return chunk >= lo
        return (chunk >= lo) & (chunk <= hi)
    return np.abs(chunk.astype(np.int16) - level) <= tol


def _rgb_near_mask(chunk, colour_i16, tol: int):
    """Boolean mask for ``(|chunk - colour_i16| <= tol).all(axis=-1)`` without int16 copy."""
    import numpy as np

    if chunk.dtype == np.uint8:
        c0, c1, c2 = int(colour_i16[0]), int(colour_i16[1]), int(colour_i16[2])
        lo0, hi0 = max(0, c0 - tol), min(255, c0 + tol)
        lo1, hi1 = max(0, c1 - tol), min(255, c1 + tol)
        lo2, hi2 = max(0, c2 - tol), min(255, c2 + tol)
        ch0 = chunk[..., 0]
        m = (ch0 >= lo0) & (ch0 <= hi0)
        ch1 = chunk[..., 1]
        m &= (ch1 >= lo1) & (ch1 <= hi1)
        ch2 = chunk[..., 2]
        m &= (ch2 >= lo2) & (ch2 <= hi2)
        return m
    return (np.abs(chunk.astype(np.int16) - colour_i16) <= tol).all(axis=-1)


def _loose_run_chunked(
    n: int,
    share_slice,
    rules: _LooseRules,
    *,
    chunk_size: int = 32,
) -> int:
    """Streaming equivalent of :func:`_loose_run` over row-share chunks.

    Checks row 0 first so non-bar edges abort without touching the rest of the
    strip, then scans forward in small chunks and stops as soon as the run
    terminates.
    """
    if n == 0:
        return 0
    gap_allowed = max(4, int(n * rules.gap_fraction))
    line_frac = rules.line_fraction
    pic_frac = rules.picture_fraction
    last = -1
    gap = 0
    pos = 0
    step = 1  # Check row 0 alone first for fast rejection on clean edges.
    cached_end = 0
    cached_pos = 0
    cached_vals = None
    broke = False
    while pos < n:
        end = min(n, pos + step)
        vals = share_slice(pos, end)
        cached_pos, cached_end, cached_vals = pos, end, vals
        for idx, fraction in enumerate(vals.tolist()):
            if fraction >= line_frac:
                last = pos + idx
                gap = 0
            elif fraction <= pic_frac:
                broke = True
                break
            else:
                gap += 1
                if gap > gap_allowed:
                    broke = True
                    break
        if broke:
            break
        pos = end
        step = chunk_size
    run = last + 1
    if run == 0 or run >= n:
        return run
    look_end = min(n, run + max(BAR_EDGE_LINES * 3, gap_allowed))
    if look_end <= run:
        return 0
    if cached_vals is not None and cached_pos <= run and look_end <= cached_end:
        min_look = float(cached_vals[run - cached_pos : look_end - cached_pos].min())
    elif cached_vals is not None and cached_pos <= run < cached_end:
        min_look = float(cached_vals[run - cached_pos :].min())
        if min_look > pic_frac and cached_end < look_end:
            min_look = min(min_look, float(share_slice(cached_end, look_end).min()))
    else:
        min_look = float(share_slice(run, look_end).min())
    return run if min_look <= pic_frac else 0


def _edge_bar(lines, *, speck_lines: int = 0) -> int:
    """Thickness of the black bar at the start of ``lines`` (ordered from the edge).

    ``lines`` is a 2-D luma array, one row per line running parallel to the
    edge. Returns 0 when the edge is not a flat black band ending in a hard
    edge against the picture. A dot within the first ``speck_lines`` lines
    (a screenshot's status bar) does not end the bar.
    """
    import numpy as np

    n = len(lines)
    if n == 0:
        return 0
    level = _fast_median_1d(lines[0])
    if level > DARK_LUMA:
        return 0

    speck_lines = min(speck_lines, n)
    if speck_lines:
        head_dist = np.abs(lines[:speck_lines].astype(np.int16) - level)
        head_near = head_dist <= BAR_TOLERANCE
        head_share = head_near.mean(axis=1)
        head_flat = head_share >= BAR_LINE_FRACTION
        if not head_flat.all():
            off = ~head_near
            ink = off & (head_dist >= head_dist.max(axis=1, keepdims=True) * BAR_SPECK_INK)
            first = np.argmax(ink, axis=1)
            last = ink.shape[1] - np.argmax(ink[:, ::-1], axis=1)
            reach = max(2, int(off.shape[1] * BAR_SPECK_FRACTION))
            specked = off.any(axis=1) & (last - first <= reach)
            where = np.flatnonzero(specked)
            if where.size:
                begins = np.concatenate(([True], np.diff(where) > reach))
                group = np.cumsum(begins) - 1
                for index in range(int(group[-1]) + 1):
                    lines_of = where[group == index]
                    own = lines_of[~head_flat[lines_of]]
                    if own.size == 0:
                        continue
                    low = lines_of[lines_of < own[0] - BAR_SPECK_RINGING]
                    high = lines_of[lines_of > own[-1] + BAR_SPECK_RINGING]
                    top = low[0] if low.size else own[0]
                    bottom = high[-1] if high.size else own[-1]
                    specked[lines_of] = bottom - top + 1 <= reach
            head_flat |= specked
        if not head_flat.all():
            run = int(np.argmin(head_flat))
        else:
            run = -1
            pos = speck_lines
    else:
        if float(_luma_near_mask(lines[0], level, BAR_TOLERANCE).mean()) < BAR_LINE_FRACTION:
            return 0
        run = -1
        pos = 1

    if run < 0:
        while pos < n:
            end = min(n, pos + 32)
            chunk_flat = _luma_near_mask(lines[pos:end], level, BAR_TOLERANCE).mean(axis=1) >= BAR_LINE_FRACTION
            if not chunk_flat.all():
                run = pos + int(np.argmin(chunk_flat))
                break
            pos = end
        else:
            return n

    if run == 0 or run >= n:
        return run
    last_flat = lines[run - 1].astype(np.int16)
    tail_end = min(n, run + COLOUR_BAR_RINGING_LINES + 1 + BAR_EDGE_LINES)
    tail_share = _luma_near_mask(lines[run:tail_end], level, BAR_TOLERANCE).mean(axis=1)
    base = run
    # Advance through JPEG MCU ringing lines at the end of a black bar, matching
    # _colour_edge_bar so bars ending inside 8x8/16x16 blocks leave no sliver.
    # A line stops the advance when too much of it is off-level, or when its
    # off-level pixels form one solid subject-like run.
    for _ in range(COLOUR_BAR_RINGING_LINES):
        if run >= n - 1:
            break
        off = ~_luma_near_mask(lines[run], level, BAR_TOLERANCE)
        if not _ringing_advanceable(off):
            break
        run += 1
    if run < n - 1 and tail_share[run - base] >= 0.5:
        line = lines[run].astype(np.int16)
        to_bar = np.abs(line - level)
        to_picture = np.abs(line - lines[run + 1].astype(np.int16))
        if float((to_bar < to_picture).mean()) >= AGGRESSIVE_LINE_FRACTION:
            run += 1
    # The hard edge may sit past the remaining ringing lines (a dark sky
    # strip with a thin subject in it): prove it within the ringing span,
    # but keep the cut where the ringing began. Only a stop line holding a
    # subject-like solid run earns the wider window; a line the colour
    # merely drifted off (diffuse, or clean off) is a gradient, not a bar.
    span = 0
    if run < n:
        stop = ~_luma_near_mask(lines[run], level, BAR_TOLERANCE)
        later = ~_luma_near_mask(lines[min(n - 1, run + 3)], level, BAR_TOLERANCE)
        if float(stop.mean()) <= 0.5 and _vertical_subject_run(stop, later):
            span = COLOUR_BAR_RINGING_LINES
    edge_end = min(n, run + span + BAR_EDGE_LINES)
    after = lines[run:edge_end].astype(np.int16)
    stepped = (np.abs(after - last_flat) > BAR_TOLERANCE).mean(axis=1)
    val_share = _luma_near_mask(lines[run:edge_end], level, BAR_TOLERANCE).mean(axis=1)
    off = np.minimum(1.0 - val_share, stepped)
    return run if off.size and off.max() >= BAR_EDGE_FRACTION else 0

def _past_luma_hairline(lines, least: int) -> int:
    """Peel past a thin (1-3px) uniform outer hairline if a full black bar stands behind it."""
    import numpy as np

    max_hl = min(3, least - 1, len(lines) - least - 1)
    if max_hl < 1:
        return 0
    level0 = _fast_median_1d(lines[0])
    if float(_luma_near_mask(lines[0], level0, BAR_TOLERANCE).mean()) < BAR_LINE_FRACTION:
        return 0
    flat = _luma_near_mask(lines[: max_hl + 1], level0, BAR_TOLERANCE).mean(axis=1) >= BAR_LINE_FRACTION
    if not flat[0] or flat.all():
        return 0
    hl = int(np.argmin(flat))
    if hl < 1 or hl > max_hl:
        return 0
    behind = _edge_bar(lines[hl:])
    return hl + behind if behind >= least else 0


def detect_borders_in_array(
    luma,
    *,
    speck: bool | tuple[bool, bool] = False,
    min_rows: int | None = None,
    min_cols: int | None = None,
) -> tuple[int, int, int, int] | None:
    """Black-bar thickness ``(top, bottom, left, right)`` for a luma array.

    Returns ``None`` when no edge carries a bar worth cropping or when the
    picture left over would be too small to be the real content. ``speck``
    lets a dot ride along in a top or bottom bar's status-bar rows, as on a
    screenshot; a pair says which of the two edges allow it.
    """
    import numpy as np

    height, width = luma.shape[:2]
    if height < 8 or width < 8:
        return None
    # A bar never reaches past the share the picture must keep, so only that
    # much of each edge is examined.
    reach_rows = height - int(np.ceil(height * MIN_CONTENT_FRACTION)) + BAR_EDGE_LINES
    reach_cols = width - int(np.ceil(width * MIN_CONTENT_FRACTION)) + BAR_EDGE_LINES
    speck_top, speck_bottom = (speck, speck) if isinstance(speck, bool) else speck
    zone = max(2, int(height * BAR_SPECK_ZONE))
    top_strip = luma[:reach_rows]
    top = _edge_bar(top_strip, speck_lines=zone if speck_top else 0)
    if top >= height:
        return None  # the whole frame is black
    bot_strip = luma[::-1][:reach_rows]
    left_strip = luma.T[:reach_cols]
    right_strip = luma.T[::-1][:reach_cols]
    bottom = _edge_bar(bot_strip, speck_lines=zone if speck_bottom else 0)
    left = _edge_bar(left_strip)
    right = _edge_bar(right_strip)

    min_r = max(MIN_BORDER_PIXELS, int(np.ceil(height * MIN_BORDER_FRACTION))) if min_rows is None else min_rows
    min_c = max(MIN_BORDER_PIXELS, int(np.ceil(width * MIN_BORDER_FRACTION))) if min_cols is None else min_cols

    if top < min_r and not speck_top:
        top = _past_luma_hairline(top_strip, min_r) or _past_rounded_corners(
            top_strip, _edge_bar, min_r, is_rgb=False
        )[0]
    if bottom < min_r and not speck_bottom:
        bottom = _past_luma_hairline(bot_strip, min_r) or _past_rounded_corners(
            bot_strip, _edge_bar, min_r, is_rgb=False
        )[0]
    if left < min_c:
        left = _past_luma_hairline(left_strip, min_c) or _past_rounded_corners(
            left_strip, _edge_bar, min_c, is_rgb=False
        )[0]
    if right < min_c:
        right = _past_luma_hairline(right_strip, min_c) or _past_rounded_corners(
            right_strip, _edge_bar, min_c, is_rgb=False
        )[0]
    top = top if top >= min_r else 0
    bottom = bottom if bottom >= min_r else 0
    left = left if left >= min_c else 0
    right = right if right >= min_c else 0
    if not (top or bottom or left or right):
        return None
    if height - top - bottom < height * MIN_CONTENT_FRACTION:
        return None
    if width - left - right < width * MIN_CONTENT_FRACTION:
        return None
    return top, bottom, left, right


# A jumped-over gap line holding one solid off-level run this wide is a
# subject (a mast, a limb, a roofline), not caption ink: caption glyphs are
# broken into short strokes, a subject's silhouette is contiguous.
LOOSE_JUMP_RUN_FRACTION = 0.20
# The same idea at a bar's ringing edge: a line may be swallowed while its
# off-level pixels are specks (JPEG ringing dots), but one solid run this
# wide is a thin subject standing in the first picture lines.
RINGING_SUBJECT_RUN_FRACTION = 0.05


def _longest_off_run(off) -> int:
    """Longest run of consecutive ``True`` in a 1-D mask (0 when none)."""
    import numpy as np

    if not off.any():
        return 0
    padded = np.concatenate(([False], off, [False]))
    diffs = np.diff(padded.astype(np.int64))
    starts = np.flatnonzero(diffs == 1)
    ends = np.flatnonzero(diffs == -1)
    return int((ends - starts).max()) if starts.size else 0


def _vertical_subject_run(stop_off, later_off) -> bool:
    """Whether ``stop_off``'s longest run stands in ``later_off`` too.

    A thin subject (a mast, a head) occupies the same columns a few lines
    down; a diagonal edge or a sky gradient's front moves or dissolves, so
    it does not count as a subject hiding in the ringing lines.
    """
    import numpy as np

    if not stop_off.any():
        return False
    padded = np.concatenate(([False], stop_off, [False]))
    diffs = np.diff(padded.astype(np.int64))
    starts = np.flatnonzero(diffs == 1)
    ends = np.flatnonzero(diffs == -1)
    longest = int(np.argmax(ends - starts))
    start, end = int(starts[longest]), int(ends[longest])
    if end - start < max(8, int(stop_off.size * RINGING_SUBJECT_RUN_FRACTION)):
        return False
    covered = int(later_off[start:end].sum())
    if covered < (end - start) // 2:
        return False
    # A diagonal front anchored at the frame edge also overlaps itself, but
    # its run widens line by line; a standing subject's width holds steady.
    padded_later = np.concatenate(([False], later_off, [False]))
    diffs_later = np.diff(padded_later.astype(np.int64))
    starts_later = np.flatnonzero(diffs_later == 1)
    ends_later = np.flatnonzero(diffs_later == -1)
    widths = [
        int(e - s)
        for s, e in zip(starts_later, ends_later)
        if s < end and e > start
    ]
    return bool(widths) and max(widths) <= (end - start) * 3 // 2


def _ringing_advanceable(off) -> bool:
    """Whether one ringing line may still be swallowed into the bar."""
    off_share = float(off.mean()) if off.size else 1.0
    if off_share > 1.0 - AGGRESSIVE_LINE_FRACTION:
        return False
    if off_share <= 1.0 - RINGING_ADVANCE_FRACTION:
        return True
    least = max(8, int(off.size * RINGING_SUBJECT_RUN_FRACTION))
    return _longest_off_run(off) < least


def _clamp_loose_jump(lines, run: int, level, tol: int, line_fraction: float, *, is_rgb: bool) -> int:
    """End a loose bar before a subject hiding in its jumped-over gap lines.

    The loose run may jump lines that sit between the bar and picture shares
    (caption ink, a watermark's rows). When one of those jumped lines holds a
    single solid off-level run wider than ``LOOSE_JUMP_RUN_FRACTION`` of the
    line, the run is a thing in the picture, so the bar stops where the
    jumping began instead of swallowing the thing with the bar.
    """
    import numpy as np

    if run <= 1:
        return run
    width = lines.shape[1]
    least_run = max(8, int(width * LOOSE_JUMP_RUN_FRACTION))
    first_gap = None
    pos = 0
    while pos < run:
        end = min(run, pos + 32)
        if is_rgb:
            share = _rgb_near_mask(lines[pos:end], level, tol).mean(axis=1)
        else:
            share = _luma_near_mask(lines[pos:end], level, tol).mean(axis=1)
        below = np.flatnonzero(share < line_fraction)
        if below.size:
            first_gap = pos + int(below[0])
            break
        pos = end
    if first_gap is None or first_gap == 0:
        return run
    for index in range(first_gap, run):
        row = lines[index]
        if is_rgb:
            off = ~_rgb_near_mask(row, level, tol)
        else:
            off = ~_luma_near_mask(row, level, tol)
        if _longest_off_run(off) >= least_run:
            return first_gap
    return run


def _aggressive_edge_bar(lines, rules: _LooseRules = _BALANCED_LOOSE) -> int:
    """Thickness of a dark bar at the start of ``lines``, loosely measured.

    A line belongs to the bar while at least ``rules.line_fraction`` of
    it sits near the bar's level — caption glyphs and encoder noise ride
    along — and short stretches of heavier ink (a watermark) are jumped.
    The bar ends at clearly-picture lines; no hard edge is required, but
    picture must actually follow within reach, so a frame that is dark all
    the way through yields its whole length and is rejected by the caller.
    """

    n = len(lines)
    if n == 0:
        return 0
    level = _fast_median_1d(lines[0])
    if level > rules.dark_luma:
        return 0
    tol = rules.tolerance
    run = _loose_run_chunked(
        n,
        lambda s, e: _luma_near_mask(lines[s:e], level, tol).mean(axis=1),
        rules,
    )
    if run == 0 or run >= n:
        return run
    run = _clamp_loose_jump(lines, run, level, tol, rules.line_fraction, is_rgb=False)
    if rules.flat_blocks is not None and not _empty_and_ruled(lines, run, level, rules):
        return 0
    return run

def _loose_run(near, rules: _LooseRules) -> int:
    """Lines of bar at the start of ``near``, each line's share at the bar's level.

    The whole length when nothing ends the bar, and 0 when what follows it
    within reach is not clearly picture.
    """
    gap_allowed = max(4, int(len(near) * rules.gap_fraction))
    last = -1
    gap = 0
    for index, fraction in enumerate(near):
        if fraction >= rules.line_fraction:
            last, gap = index, 0
        elif fraction <= rules.picture_fraction:
            break
        else:
            gap += 1
            if gap > gap_allowed:
                break
    run = last + 1
    if run == 0 or run >= len(near):
        return run
    lookahead = near[run : run + max(BAR_EDGE_LINES * 3, gap_allowed)]
    return run if lookahead.size and float(lookahead.min()) <= rules.picture_fraction else 0


def _empty_and_ruled(lines, run: int, level, rules: _LooseRules) -> bool:
    """Whether the first ``run`` lines hold nothing and stop at a ruled line.

    ``lines`` is luma with a scalar ``level``, or RGB with a colour. Read in
    blocks, a bar is one level throughout (sparse ink aside) and the picture
    steps off it along most of the line where it ends; a dark part of a
    picture drifts from block to block and ends raggedly.
    """
    import numpy as np

    if run <= 0:
        return False
    if lines.ndim == 2:
        lines = lines[:, :, None]
    across, channels = lines.shape[1], lines.shape[2]
    size = max(4, across // BAR_BLOCKS_ACROSS)
    tall = min(size, run)
    rows, columns = run // tall, across // size
    if columns == 0:
        return False
    blocks = (
        lines[: rows * tall, : columns * size]
        .reshape(rows, tall, columns, size, channels)
        .mean(axis=(1, 3), dtype=np.float32)
    )
    level_blocks = (np.abs(blocks - level) <= BAR_BLOCK_TOLERANCE).all(axis=2)
    if float(level_blocks.mean()) < rules.flat_blocks:
        return False
    if rules.straight_edge is None:
        return True
    if rules.ruled_above_dark_only:
        luma_level = (
            float(np.dot(level, (0.299, 0.587, 0.114)))
            if np.ndim(level) > 0
            else float(level)
        )
        if luma_level <= DARK_LUMA:
            return True
    # The step is where the bar stops, not somewhere in the lines after it: a
    # dark sky that fades for a hundred rows before a roofline has no edge.
    depth = min(3, run)
    outer = lines[run - depth : run].mean(axis=0, dtype=np.float32)
    for start in range(run, min(run + BAR_EDGE_LINES, len(lines) - depth) + 1):
        inner = lines[start : start + depth].mean(axis=0, dtype=np.float32)
        stepped = (np.abs(inner - outer) >= BAR_STEP_CONTRAST).any(axis=1)
        if float(stepped.mean()) >= rules.straight_edge:
            return True
    return False


def detect_borders_aggressive(
    luma, rules: _LooseRules = _BALANCED_LOOSE
) -> tuple[int, int, int, int] | None:
    """Loose black-bar thickness ``(top, bottom, left, right)`` for a luma array.

    The aggressive counterpart of :func:`detect_borders_in_array`: same size
    and content limits, but bars may be dark gray, noisy, and hold sparse
    ink. Callers must run the human guard before suggesting these bars.
    """
    import numpy as np

    height, width = luma.shape[:2]
    if height < 8 or width < 8:
        return None
    reach_rows = height - int(np.ceil(height * MIN_CONTENT_FRACTION)) + BAR_EDGE_LINES
    reach_cols = width - int(np.ceil(width * MIN_CONTENT_FRACTION)) + BAR_EDGE_LINES
    top = _aggressive_edge_bar(luma[:reach_rows], rules)
    if top >= height:
        return None
    bottom = _aggressive_edge_bar(luma[::-1][:reach_rows], rules)
    left = _aggressive_edge_bar(luma.T[:reach_cols], rules)
    right = _aggressive_edge_bar(luma.T[::-1][:reach_cols], rules)
    min_rows = max(MIN_BORDER_PIXELS, int(np.ceil(height * rules.min_fraction)))
    min_cols = max(MIN_BORDER_PIXELS, int(np.ceil(width * rules.min_fraction)))
    top = top if top >= min_rows else 0
    bottom = bottom if bottom >= min_rows else 0
    left = left if left >= min_cols else 0
    right = right if right >= min_cols else 0
    if not (top or bottom or left or right):
        return None
    if height - top - bottom < height * MIN_CONTENT_FRACTION:
        return None
    if width - left - right < width * MIN_CONTENT_FRACTION:
        return None
    return top, bottom, left, right


def _colour_edge_bar(lines) -> int:
    """Thickness of the flat bar of one colour at the start of ``lines``.

    ``lines`` is an RGB array, one row per line running parallel to the edge,
    ordered from it. Black bars are :func:`_edge_bar`'s; this answers for
    every other colour, and returns 0 unless the bar is flat on all three
    channels and ends in a hard edge against the picture.
    """
    import numpy as np

    n = len(lines)
    if n == 0:
        return 0
    colour = _fast_median_rgb(lines[0])
    if float(colour @ (0.299, 0.587, 0.114)) <= DARK_LUMA:
        return 0
    colour_i16 = colour.astype(np.int16)
    if float(_rgb_near_mask(lines[0], colour_i16, BAR_TOLERANCE).mean()) < BAR_LINE_FRACTION:
        return 0
    pos = 1
    run = -1
    while pos < n:
        end = min(n, pos + 32)
        chunk_flat = (
            _rgb_near_mask(lines[pos:end], colour_i16, BAR_TOLERANCE).mean(axis=1)
            >= BAR_LINE_FRACTION
        )
        if not chunk_flat.all():
            run = pos + int(np.argmin(chunk_flat))
            break
        pos = end
    if run <= 0:
        return 0  # one colour as far as a bar may reach: a backdrop, not a frame
    last_flat = lines[run - 1].astype(np.int16)
    chroma_ring_max = min(n - 1, run + JPEG_CHROMA_RINGING_LINES)
    tail_end = min(n, chroma_ring_max + 1 + BAR_EDGE_LINES)
    tail_share = _rgb_near_mask(lines[run:tail_end], colour_i16, BAR_TOLERANCE).mean(axis=1)
    base = run
    # The bar's last lines take the ringing of the edge beside them and are
    # no longer flat, yet are still bar while most of each sits at its colour:
    # left behind, a white hairline shows on the cropped picture as a black
    # one never would.
    for _ in range(COLOUR_BAR_RINGING_LINES):
        if run >= n - 1:
            break
        off = ~_rgb_near_mask(lines[run], colour_i16, BAR_TOLERANCE)
        if not _ringing_advanceable(off):
            break
        run += 1
    # At typical web/social JPEG qualities (q=70-85), 8x8 DCT + 4:2:0 16x16
    # chroma MCU ringing inside the boundary block can span up to 15 rows and
    # dip tail_share below 85% while rows still oscillate around the bar's
    # colour (median within BAR_TOLERANCE and >=85% within 2*BAR_TOLERANCE)
    # right before a sharp single-row jump into the picture. Smooth gradients
    # never jump > BAR_TOLERANCE in a single row.
    if run < chroma_ring_max:
        cand = run
        while cand < chroma_ring_max:
            row = lines[cand]
            off2 = ~_rgb_near_mask(row, colour_i16, 2 * BAR_TOLERANCE)
            if not _ringing_advanceable(off2):
                break
            if float(np.abs(_fast_median_rgb(row) - colour).max()) > BAR_TOLERANCE:
                break
            cand += 1
        if cand > run:
            for e in range(cand, min(n, cand + 2)):
                row_e = lines[e].astype(np.int16)
                prev_e = lines[e - 1].astype(np.int16)
                step_prev = float((np.abs(row_e - prev_e) > BAR_TOLERANCE).any(axis=1).mean())
                step_flat = float((np.abs(row_e - last_flat) > BAR_TOLERANCE).any(axis=1).mean())
                off_bar = 1.0 - float(tail_share[e - base])
                if min(step_prev, step_flat, off_bar) >= COLOUR_BAR_EDGE_FRACTION:
                    run = e
                    break
    # A JPEG stores colour at half height, so a bar's last line can share its
    # colour with the picture's first and sit between the two: still bar
    # where most of it is nearer the bar's colour than the line after it.
    if run < n - 1:
        line = lines[run].astype(np.int16)
        to_bar = np.abs(line - colour_i16).sum(axis=1)
        to_picture = np.abs(line - lines[run + 1].astype(np.int16)).sum(axis=1)
        if float((to_bar < to_picture).mean()) >= AGGRESSIVE_LINE_FRACTION:
            run += 1
    # The edge is a step from the bar's last flat line, not a drift from its
    # first: a sky that shades smoothly out of tolerance has left the colour
    # without ever leaving the lines just before. The step may sit past the
    # remaining ringing lines; prove it within that span, keep the cut where
    # the ringing began. Only a stop line holding a subject-like solid run
    # earns the wider window; a line the colour merely drifted off (diffuse,
    # or clean off) is a gradient, not a bar edge.
    span = 0
    if run < n:
        stop = ~_rgb_near_mask(lines[run], colour_i16, BAR_TOLERANCE)
        later = ~_rgb_near_mask(lines[min(n - 1, run + 3)], colour_i16, BAR_TOLERANCE)
        if float(stop.mean()) <= 0.5 and _vertical_subject_run(stop, later):
            span = JPEG_CHROMA_RINGING_LINES
    edge_end = min(n, run + span + BAR_EDGE_LINES)
    after = lines[run:edge_end].astype(np.int16)
    stepped = (np.abs(after - last_flat) > BAR_TOLERANCE).any(axis=2).mean(axis=1)
    val_share = _rgb_near_mask(lines[run:edge_end], colour_i16, BAR_TOLERANCE).mean(axis=1)
    off = np.minimum(1.0 - val_share, stepped)
    return run if off.size and off.max() >= COLOUR_BAR_EDGE_FRACTION else 0


def _loose_colour_edge_bar(lines, rules: _LooseRules = _COLOUR_LOOSE) -> int:
    """Thickness of a colour bar at the start of ``lines`` that may hold ink.

    The any-colour counterpart of :func:`_aggressive_edge_bar`: most of each
    line sits at the bar's colour, the bar's blocks hold nothing, and the
    picture steps off it along a ruled line.
    """
    import numpy as np

    n = len(lines)
    if n == 0:
        return 0
    colour = _fast_median_rgb(lines[0])
    if float(colour @ (0.299, 0.587, 0.114)) <= rules.dark_luma:
        return 0
    colour_i16 = colour.astype(np.int16)
    tol = rules.tolerance
    run = _loose_run_chunked(
        n,
        lambda s, e: _rgb_near_mask(lines[s:e], colour_i16, tol).mean(axis=1),
        rules,
    )
    if run == 0 or run >= n:
        return 0
    run = _clamp_loose_jump(lines, run, colour_i16, tol, rules.line_fraction, is_rgb=True)
    return run if _empty_and_ruled(lines, run, colour.astype(np.float32), rules) else 0


def _past_rounded_corners(
    lines, measure, least: int, *, is_rgb: bool = True
) -> tuple[int, int]:
    """Peel past small symmetric outer rounded screen/card corners if a full bar follows."""
    import numpy as np

    across = lines.shape[1]
    margin = max(6, int(across * 0.08))
    max_corner = min(len(lines) // 3, margin)
    if across < margin * 3 or max_corner < 4:
        return 0, 0
    mid0 = lines[0, margin : across - margin]
    colour = _fast_median_rgb(mid0) if is_rgb else _fast_median_1d(mid0)
    colour_i16 = colour.astype(np.int16) if is_rgb else float(colour)
    mid_near = (
        _rgb_near_mask(mid0, colour_i16, BAR_TOLERANCE)
        if is_rgb
        else _luma_near_mask(mid0, colour_i16, BAR_TOLERANCE)
    )
    if float(mid_near.mean()) < BAR_LINE_FRACTION:
        return 0, 0
    probe = lines[: max_corner + 1]
    near = (
        _rgb_near_mask(probe, colour_i16, BAR_TOLERANCE)
        if is_rgb
        else _luma_near_mask(probe, colour_i16, BAR_TOLERANCE)
    )
    row_flat = near.mean(axis=1) >= BAR_LINE_FRACTION
    if row_flat[0] or not row_flat[1:].any():
        return 0, 0
    c_end = int(np.argmax(row_flat[1:])) + 1
    # In JPEG-compressed rounded corners, a stray ringing row immediately after
    # the geometric corner radius can dip slightly below BAR_LINE_FRACTION inside
    # the outer corner margins; advance past it while deviations stay strictly in
    # the outer margins and a flat bar row follows within the corner probe.
    while (
        c_end + 1 < len(row_flat)
        and not row_flat[c_end + 1]
        and not (~near[c_end + 1, margin : across - margin]).any()
        and row_flat[c_end + 2 :].any()
    ):
        c_end = c_end + 2 + int(np.argmax(row_flat[c_end + 2 :]))
    # Middle must stay flat across all corner rows, and deviations must stay
    # strictly inside the outer corner margins while shrinking inward.
    if not (near[:c_end, margin : across - margin].mean(axis=1) >= BAR_LINE_FRACTION).all():
        return 0, 0
    corner_off = ~near[:c_end]
    if corner_off[:, margin : across - margin].any():
        return 0, 0
    counts = corner_off.sum(axis=1)
    if c_end >= 2 and (np.diff(counts) > 4).any():
        return 0, 0
    behind = measure(lines[c_end:])
    if behind < least:
        return 0, 0
    bar_colour = np.median(lines[c_end], axis=0)
    if float(np.abs(bar_colour - colour).max()) > BAR_TOLERANCE:
        return 0, 0
    return c_end + behind, c_end

def _peel_frame_inner_edge(strip, bar_colour, *, max_shadow: int) -> int:
    """Trim a subtle drop shadow and/or 1-2px decorative inner rule right inside a peeled frame.

    Called ONLY on an edge that already had a confirmed colour bar peeled,
    after the outer frame has been trimmed to the photo's span. Never triggers
    on flat hazy skies because the kept content immediately behind the trim
    must step sharply into textured picture detail.
    """
    import numpy as np

    n = len(strip)
    if n < 18:
        return 0
    bar_f = bar_colour.astype(np.float32)
    bar_chroma = float(bar_f.max() - bar_f.min())

    def trim_inner_rule(sub) -> int:
        if len(sub) < 16:
            return 0
        rule_col = _fast_median_rgb(sub[0])
        if float(np.abs(rule_col - bar_f).max()) <= BAR_TOLERANCE:
            return 0
        rule_i16 = rule_col.astype(np.int16)
        if float(_rgb_near_mask(sub[0], rule_i16, BAR_TOLERANCE).mean()) < 0.96:
            return 0
        k = 1
        if (
            len(sub) > 2
            and float(_rgb_near_mask(sub[1], rule_i16, BAR_TOLERANCE).mean()) >= 0.96
            and float(np.abs(_fast_median_rgb(sub[1]) - rule_col).max()) <= BAR_TOLERANCE
        ):
            k = 2
        nxt = sub[k]
        if float((np.abs(nxt.astype(np.int16) - rule_i16) > BAR_TOLERANCE).any(axis=1).mean()) < COLOUR_BAR_EDGE_FRACTION:
            return 0
        # Ensure we are entering real picture detail, not a second flat band/sky.
        nxt_med = _fast_median_rgb(nxt).astype(np.int16)
        nxt_flat = float(_rgb_near_mask(nxt, nxt_med, BAR_TOLERANCE).mean())
        after = sub[k : min(len(sub), k + 16)].astype(np.int16)
        after_hf = float(np.abs(after[:, 1:, :] - after[:, :-1, :]).mean(axis=(1, 2)).mean())
        if nxt_flat >= 0.92 and after_hf < 4.0:
            return 0
        return k

    def trim_drop_shadow(sub) -> int:
        limit = min(max_shadow, len(sub) - 16)
        if limit < 2:
            return 0
        prev_med = bar_f
        shadow_rows = 0
        shadow_hf_sum = 0.0
        saw_darker = False
        for r in range(limit):
            row = sub[r]
            row_i16 = row.astype(np.int16)
            diff_along = float(np.abs(row_i16[1:] - row_i16[:-1]).mean())
            if diff_along > 2.5:
                break
            med = _fast_median_rgb(row).astype(np.float32)
            if float(_rgb_near_mask(row, med.astype(np.int16), BAR_TOLERANCE).mean()) < 0.90:
                break
            # Shadow must stay darker/neutral relative to the outer mat, darken
            # monotonically inward (with 4-unit tolerance for rounding/JPEG),
            # and not introduce vivid unrelated chromaticity.
            if (med > bar_f + 6.0).any() or (med > prev_med + 4.0).any():
                break
            darken = float((bar_f - med).max())
            if darken > 140.0:
                break
            if float(med.max() - med.min()) > bar_chroma + 18.0:
                break
            if darken >= 6.0:
                saw_darker = True
            prev_med = med
            shadow_hf_sum += diff_along
            shadow_rows = r + 1
        if shadow_rows < 1 or not saw_darker:
            return 0
        shadow_hf = shadow_hf_sum / shadow_rows
        last_shadow = sub[shadow_rows - 1].astype(np.int16)
        nxt = sub[shadow_rows]
        step = float(
            (np.abs(nxt.astype(np.int16) - last_shadow) > BAR_TOLERANCE).any(axis=1).mean()
        )
        if step < COLOUR_BAR_EDGE_FRACTION:
            return 0
        after = sub[shadow_rows : min(len(sub), shadow_rows + 16)].astype(np.int16)
        after_hf = float(np.abs(after[:, 1:, :] - after[:, :-1, :]).mean(axis=(1, 2)).mean())
        if after_hf < max(4.0, 2.5 * shadow_hf):
            return 0
        return shadow_rows

    trimmed = trim_drop_shadow(strip)
    if trimmed:
        trimmed += trim_inner_rule(strip[trimmed:])
        return trimmed
    return trim_inner_rule(strip)


def detect_colour_bars(
    rgb,
    *,
    loose: bool = False,
    interface: tuple[bool, bool] = (False, False),
    min_rows: int | None = None,
    min_cols: int | None = None,
) -> tuple[int, int, int, int] | None:
    """Flat non-black bar thickness ``(top, bottom, left, right)`` for an RGB array.

    The any-colour counterpart of :func:`detect_borders_in_array`, with the
    same size and content limits: white, gray and coloured frames. ``loose``
    measures them as the aggressive level does, ink and all. ``interface``
    says the top or bottom of ``rgb`` is where a screenshot's interface was
    cut away: the walk that cut it already found where the picture begins,
    so a colour bar there counts only as one side of a frame, its colour cut
    from another edge too.
    """
    import numpy as np

    height, width = rgb.shape[:2]
    if height < 8 or width < 8:
        return None
    keep_rows = int(np.ceil(height * MIN_CONTENT_FRACTION))
    keep_cols = int(np.ceil(width * MIN_CONTENT_FRACTION))
    min_r = max(MIN_BORDER_PIXELS, int(np.ceil(height * MIN_BORDER_FRACTION))) if min_rows is None else min_rows
    min_c = max(MIN_BORDER_PIXELS, int(np.ceil(width * MIN_BORDER_FRACTION))) if min_cols is None else min_cols
    measure = _loose_colour_edge_bar if loose else _colour_edge_bar
    top = bottom = left = right = 0
    # Track (prev_thickness, new_thickness, bar_colour) per edge across passes so
    # _without_page_ground / _framed_past_interface inspect the peeled bar colour.
    layers: list[list[tuple[int, int, Any]]] = [[], [], [], []]
    # A side is a bar once the picture runs along most of it, which it may
    # only do after another side has gone: a picture set to one side of a
    # white canvas loses the wide margins first and then the one above it.
    for _ in range(COLOUR_BAR_PASSES):
        inner = rgb[top : height - bottom, left : width - right]
        reach_rows = inner.shape[0] - keep_rows + BAR_EDGE_LINES
        reach_cols = inner.shape[1] - keep_cols + BAR_EDGE_LINES
        if reach_rows <= BAR_EDGE_LINES or reach_cols <= BAR_EDGE_LINES:
            break
        sideways = inner.transpose(1, 0, 2)
        strips = (
            (inner[:reach_rows], min_r),
            (inner[::-1][:reach_rows], min_r),
            (sideways[:reach_cols], min_c),
            (sideways[::-1][:reach_cols], min_c),
        )
        raw_found = [_past_edge_artifact(measure, s, m) for s, m in strips]
        found = tuple(
            thickness if thickness >= least else 0
            for (thickness, _off), (_, least) in zip(raw_found, strips)
        )
        if not any(found):
            break
        if height - top - bottom - found[0] - found[1] < height * MIN_CONTENT_FRACTION:
            break
        if width - left - right - found[2] - found[3] < width * MIN_CONTENT_FRACTION:
            break
        cur = (top, bottom, left, right)
        for edge, ((thickness, offset), (strip, _)) in enumerate(zip(raw_found, strips)):
            if found[edge]:
                line_idx = min(offset, found[edge] - 1)
                bar_colour = np.median(strip[line_idx], axis=0).astype(np.int16)
                layers[edge].append((cur[edge], cur[edge] + found[edge], bar_colour))
        top, bottom = top + found[0], bottom + found[1]
        left, right = left + found[2], right + found[3]
    if not (top or bottom or left or right):
        return None
    bars = _without_page_ground(rgb, (top, bottom, left, right), layers=layers)
    if any(interface) and any(bars):
        bars = _framed_past_interface(rgb, bars, interface, layers=layers)
    if not any(bars):
        return None
    # Trim any subtle drop shadow or 1-2px decorative inner rule along edges
    # that survived page-ground and interface checks.
    active = _active_layer_colours(layers, bars)
    bt, bb, bl, br = bars
    inner = rgb[bt : height - bb, bl : width - br]
    if inner.shape[0] >= 20 and inner.shape[1] >= 20:
        max_shadow_v = min(20, max(6, int(height * 0.02)))
        max_shadow_h = min(20, max(6, int(width * 0.02)))
        sideways = inner.transpose(1, 0, 2)
        dt = _peel_frame_inner_edge(inner, active[0][-1][2], max_shadow=max_shadow_v) if (bt and active[0]) else 0
        db = _peel_frame_inner_edge(inner[::-1], active[1][-1][2], max_shadow=max_shadow_v) if (bb and active[1]) else 0
        dl = _peel_frame_inner_edge(sideways, active[2][-1][2], max_shadow=max_shadow_h) if (bl and active[2]) else 0
        dr = _peel_frame_inner_edge(sideways[::-1], active[3][-1][2], max_shadow=max_shadow_h) if (br and active[3]) else 0
        if height - (bt + dt) - (bb + db) >= height * MIN_CONTENT_FRACTION:
            bt += dt
            bb += db
        if width - (bl + dl) - (br + dr) >= width * MIN_CONTENT_FRACTION:
            bl += dl
            br += dr
        bars = (bt, bb, bl, br)
    return bars if any(bars) else None


def _past_edge_artifact(measure, lines, least: int) -> tuple[int, int]:
    """``(thickness, bar_start_offset)`` peeling past an outer hairline or corner mask."""
    import numpy as np

    found = measure(lines)
    if found >= least or least < 2:
        return found, 0
    hairline = found
    if not hairline:  # a black line is not this measure's to find
        colour = _fast_median_rgb(lines[0]).astype(np.int16)
        if float(_rgb_near_mask(lines[0], colour, BAR_TOLERANCE).mean()) >= BAR_LINE_FRACTION:
            flat = _rgb_near_mask(lines[:least], colour, BAR_TOLERANCE).mean(axis=1) >= BAR_LINE_FRACTION
            if flat[0] and not flat.all():
                hairline = int(np.argmin(flat))
    if hairline:
        behind = measure(lines[hairline:])
        if behind >= least:
            return hairline + behind, hairline
    corner_found, corner_offset = _past_rounded_corners(lines, measure, least, is_rgb=True)
    if corner_found >= least:
        return corner_found, corner_offset
    return found, 0

def _past_hairline(measure, lines, least: int) -> int:
    """``measure(lines)``, or the bar standing behind a hairline at the edge.

    A file cut or exported a pixel wide of its frame carries a line or two
    of another colour outside the bar. Too thin to be a bar itself, it would
    hide the one behind it; when a full bar follows it, both go.
    """
    return _past_edge_artifact(measure, lines, least)[0]


def _edge_colours(rgb, bars: tuple[int, int, int, int] | None = None):
    """The bar colour for each edge: top, bottom, left, right.

    When ``bars`` is provided, samples the actual peeled bar interior (skipping
    outer hairlines/corner masks) rather than raw row/column 0.
    """
    import numpy as np

    lines = (rgb, rgb[::-1], rgb.transpose(1, 0, 2), rgb.transpose(1, 0, 2)[::-1])
    out = []
    for edge, strip in enumerate(lines):
        if bars and bars[edge] > 0:
            idx = bars[edge] // 2
            out.append(np.median(strip[idx], axis=0).astype(np.int16))
        else:
            out.append(np.median(strip[0], axis=0).astype(np.int16))
    return out


def _active_layer_colours(layers, bars):
    """Active peeled layers matching each edge's current thickness."""
    active = []
    for edge, thickness in enumerate(bars):
        kept_layers = [layer for layer in layers[edge] if layer[1] <= thickness]
        active.append(kept_layers)
    return active


def _framed_past_interface(
    rgb, bars, interface: tuple[bool, bool], *, layers=None
):
    """``bars`` less a top or bottom bar that follows interface and frames nothing."""
    import numpy as np

    result = list(bars)
    if layers is None:
        colours = _edge_colours(rgb, bars)
        for edge in (0, 1):
            if not (interface[edge] and result[edge]):
                continue
            framed = any(
                result[other]
                and int(np.abs(colours[other] - colours[edge]).max()) <= BAR_TOLERANCE
                for other in range(4)
                if other != edge
            )
            if not framed:
                result[edge] = 0
        return tuple(result)

    active = _active_layer_colours(layers, result)
    for edge in (0, 1):
        if not (interface[edge] and result[edge]):
            continue
        other_colours = [
            layer[2]
            for other in range(4)
            if other != edge and result[other]
            for layer in active[other]
        ]
        while active[edge]:
            top_layer = active[edge][-1]
            framed = any(
                int(np.abs(col - top_layer[2]).max()) <= BAR_TOLERANCE
                for col in other_colours
            )
            if framed:
                break
            active[edge].pop()
            result[edge] = top_layer[0]
    return tuple(result)


def _without_page_ground(
    rgb, bars: tuple[int, int, int, int], *, layers=None
) -> tuple[int, int, int, int]:
    """``bars`` less every edge whose colour is the ground of what is kept."""
    height, width = rgb.shape[:2]
    grounds: dict[tuple[int, ...], bool] = {}

    def is_ground(kept, colour) -> bool:
        key = (kept.shape[0], kept.shape[1], *(int(v) for v in colour))
        if key not in grounds:
            near = _rgb_near_mask(kept, colour, BAR_TOLERANCE)
            rows = _share_between(near.mean(axis=1) >= BAR_LINE_FRACTION)
            columns = _share_between(near.mean(axis=0) >= BAR_LINE_FRACTION)
            grounds[key] = max(rows, columns) > COLOUR_GROUND_FRACTION
        return grounds[key]

    result = list(bars)
    if layers is None:
        top, bottom, left, right = bars
        kept = rgb[top : height - bottom, left : width - right]
        colours = _edge_colours(rgb, bars)
        for edge, thickness in enumerate(bars):
            if thickness and is_ground(kept, colours[edge]):
                result[edge] = 0
        return tuple(result)

    active = _active_layer_colours(layers, result)
    changed = True
    while changed:
        changed = False
        top, bottom, left, right = result
        kept = rgb[top : height - bottom, left : width - right]
        for edge in range(4):
            if not active[edge]:
                continue
            top_layer = active[edge][-1]
            if is_ground(kept, top_layer[2]):
                active[edge].pop()
                result[edge] = top_layer[0]
                changed = True
                break
    return tuple(result)


def _share_between(blank) -> float:
    """Share of ``blank`` (one flag per line) set with unset lines on both sides."""
    import numpy as np

    filled = np.flatnonzero(~blank)
    if filled.size == 0:
        return 1.0
    return float(blank[filled[0] : filled[-1] + 1].sum()) / blank.size


def _detect_gradient_bars(rgb, *, min_rows: int, min_cols: int) -> tuple[int, int, int, int] | None:
    """Smooth bilateral gradient/vignette bars (e.g. IG Stories linear or radial vignette).

    Requires paired smooth bands on BOTH opposing edges (top+bottom or
    left+right) ending in ruler-straight horizontal/vertical discontinuities
    against markedly higher-texture interior picture content, so single-sided
    natural sky/sunset gradients remain untouched. Allows smooth horizontal
    curvature (vignette) along each row while rejecting textured or stepped
    picture rows.
    """
    import numpy as np

    height, width = rgb.shape[:2]
    if height < 32 or width < 32:
        return None

    def chunk_profiles(raw_chunk):
        """Return ``(ok_mask, diff_along, bin_profiles)`` for a ``(r, m, 3)`` chunk."""
        r, m = raw_chunk.shape[:2]
        chunk_i16 = raw_chunk.astype(np.int16)
        diff_along = np.abs(chunk_i16[:, 1:, :] - chunk_i16[:, :-1, :]).mean(axis=(1, 2))
        nbins = max(4, min(16, m // 16))
        bw = m // nbins
        usable = nbins * bw
        # Compute per-bin mean RGB across the row to capture smooth horizontal vignette.
        bins = chunk_i16[:, :usable, :].reshape(r, nbins, bw, 3).mean(axis=2, dtype=np.float32)
        # Reject any sharp horizontal step inside the bar (smooth vignettes vary gently).
        bin_step = np.abs(bins[:, 1:, :] - bins[:, :-1, :]).max(axis=(1, 2))
        ok = (diff_along <= 2.0) & (bin_step <= 18.0)
        if not ok.any():
            return ok, diff_along, bins
        # Piecewise-linear horizontal trend evaluated at every column.
        xs = np.linspace(0.0, nbins - 1.0, m, dtype=np.float32)
        idx0 = np.floor(xs).astype(np.int32)
        idx1 = np.minimum(idx0 + 1, nbins - 1)
        frac = (xs - idx0)[None, :, None]
        active = np.flatnonzero(ok)
        b_act = bins[active]
        trend = b_act[:, idx0, :] * (1.0 - frac) + b_act[:, idx1, :] * frac
        resid = np.abs(raw_chunk[active].astype(np.float32) - trend).max(axis=2)
        near_share = (resid <= BAR_TOLERANCE + 2).mean(axis=1)
        ok[active] &= near_share >= 0.99
        return ok, diff_along, bins

    def axis_pair(arr, min_bar: int) -> tuple[int, int]:
        n, m = arr.shape[:2]
        max_bar = int(n * 0.40)
        if max_bar < min_bar or m < 32:
            return 0, 0
        # Both opposing outer rows must be smooth before scanning any interior rows.
        ok0, _, _ = chunk_profiles(arr[0:1])
        if not ok0[0]:
            return 0, 0
        ok1, _, _ = chunk_profiles(arr[n - 1 : n])
        if not ok1[0]:
            return 0, 0

        def walk(rev: bool) -> int:
            s_arr = arr[::-1] if rev else arr
            run = 0
            prof0 = None
            prev_prof = None
            diff_sum = 0.0
            pos = 0
            chunk_size = 16
            while pos < max_bar:
                end = min(max_bar, pos + chunk_size)
                raw_chunk = s_arr[pos:end]
                ok, diff_along, bins = chunk_profiles(raw_chunk)
                stopped = False
                for k in range(end - pos):
                    if not ok[k]:
                        stopped = True
                        break
                    cur_prof = bins[k]
                    if prev_prof is not None and float(np.abs(cur_prof - prev_prof).max()) > 5.5:
                        stopped = True
                        break
                    if prof0 is None:
                        prof0 = cur_prof
                    prev_prof = cur_prof
                    diff_sum += float(diff_along[k])
                    run = pos + k + 1
                if stopped:
                    break
                pos = end
            if run < min_bar or run + 4 >= n or prof0 is None or prev_prof is None:
                return 0
            # Must genuinely vary along the gradient or vignette axis (pure flat bars
            # belong to detect_colour_bars).
            vert_var = float(np.abs(prof0 - prev_prof).max())
            horiz_var = float((prof0.max(axis=0) - prof0.min(axis=0)).max())
            if vert_var < 10.0 and horiz_var < 14.0:
                return 0
            bar_hf = diff_sum / run
            outer = s_arr[run - 1].astype(np.float32)
            outer_i16 = s_arr[run - 1].astype(np.int16)
            for d in range(3):
                inner = s_arr[run + d].astype(np.float32)
                stepped = (np.abs(inner - outer) >= BAR_STEP_CONTRAST).any(axis=1)
                if float(stepped.mean()) >= 0.80:
                    # Must enter textured content rather than another flat band.
                    after = s_arr[run + d : min(n, run + d + 24)].astype(np.int16)
                    after_hf = float(
                        np.abs(after[:, 1:, :] - after[:, :-1, :]).mean(axis=(1, 2)).mean()
                    )
                    if after_hf >= max(4.0, 2.5 * bar_hf):
                        return run
            # Advance across JPEG 8x8/16x16 ringing rows right before the sharp
            # picture boundary so JPEG-compressed story gradients are found cleanly
            # and cut at the exact picture seam rather than 4-6px short.
            ring_limit = min(n - 2, run + JPEG_CHROMA_RINGING_LINES + 2)
            for e in range(run, ring_limit):
                row_e = s_arr[e].astype(np.float32)
                step_outer = float(
                    (np.abs(row_e - outer) >= BAR_STEP_CONTRAST).any(axis=1).mean()
                )
                step_prev = float(
                    (np.abs(row_e - s_arr[e - 1].astype(np.float32)) >= BAR_STEP_CONTRAST)
                    .any(axis=1)
                    .mean()
                )
                if step_outer >= 0.80 and step_prev >= 0.65:
                    after = s_arr[e : min(n, e + 24)].astype(np.int16)
                    after_hf = float(
                        np.abs(after[:, 1:, :] - after[:, :-1, :]).mean(axis=(1, 2)).mean()
                    )
                    if after_hf >= max(4.0, 2.5 * bar_hf):
                        return e
                # Only keep walking across rows that are still JPEG ringing of the gradient.
                row_i16 = s_arr[e].astype(np.int16)
                row_diff = float(np.abs(row_i16[1:] - row_i16[:-1]).mean())
                if row_diff > 14.0:
                    break
                # Compare per-column against the last smooth gradient row so horizontal
                # vignette variation is respected across JPEG ringing lines.
                near_outer = (
                    np.abs(row_i16 - outer_i16).max(axis=1) <= 2 * BAR_TOLERANCE
                ).mean()
                if float(near_outer) < 0.65:
                    break
            return 0

        t1 = walk(False)
        if t1 < min_bar:
            return 0, 0
        t2 = walk(True)
        if t2 >= min_bar and (n - t1 - t2 >= n * MIN_CONTENT_FRACTION):
            return t1, t2
        return 0, 0

    top, bottom = axis_pair(rgb, min_rows)
    left, right = axis_pair(rgb.transpose(1, 0, 2), min_cols)
    if not (top or bottom or left or right):
        return None
    return top, bottom, left, right

def _detect_blurred_image_bars(
    luma, rgb
) -> tuple[int, int, int, int] | None:
    """Detect bilateral blurred/mirrored pillarbox or letterbox bars on a still image.

    Strictly guarded against shallow-DOF bokeh and lens vignette: requires
    symmetric bilateral bars, ultra-smooth outer Laplacian energy with non-flat
    macro colour variation (excluding solid frames/walls), and ruler-straight
    single-seam alignment across at least 7 of 8 independent orthogonal strips
    with a crisp RGB step along the seam.
    """
    import numpy as np

    h, w = luma.shape[:2]
    if h < 64 or w < 64 or rgb is None or rgb.shape[:2] != (h, w):
        return None

    # Downscale large images to <=1024px for fast detection, then refine the
    # seam to exact native pixels in a narrow strip.
    longest = max(w, h)
    if longest > SCREEN_MAX_SIDE:
        scale = SCREEN_MAX_SIDE / longest
        sw = max(64, round(w * scale))
        sh = max(64, round(h * scale))
        from PIL import Image

        work_luma = np.asarray(
            Image.fromarray(luma).resize((sw, sh), Image.Resampling.BOX)
        )
        work_rgb = np.asarray(
            Image.fromarray(rgb).resize((sw, sh), Image.Resampling.BOX)
        )
    else:
        work_luma = luma
        work_rgb = rgb

    wh, ww = work_luma.shape[:2]
    g = work_luma.astype(np.int16)
    c = g[1:-1, 1:-1]
    base_lap = np.abs(4 * c - g[:-2, 1:-1] - g[2:, 1:-1] - g[1:-1, :-2] - g[1:-1, 2:])

    def check_axis(axis: int) -> tuple[int, int] | None:
        # axis=1: left/right pillarbox; axis=0: top/bottom letterbox
        dim = ww if axis == 1 else wh
        cross = wh if axis == 1 else ww
        min_bar = max(16, int(dim * 0.08))
        max_bar = int(dim * 0.42)
        if min_bar >= max_bar or dim < 64 or cross < 64:
            return None
        lap = base_lap if axis == 1 else base_lap.T
        arr_rgb = work_rgb if axis == 1 else work_rgb.transpose(1, 0, 2)
        arr_luma = work_luma if axis == 1 else work_luma.T

        prof = np.zeros(dim, dtype=np.float32)
        prof[1:-1] = lap.mean(axis=0)
        prof[0] = prof[1]
        prof[-1] = prof[-2]

        # Fast outer-edge reject: both outer margins must be genuinely blurred.
        margin = max(4, min(12, min_bar // 4))
        if float(np.mean(prof[margin : min_bar - 2])) > 3.2:
            return None
        if float(np.mean(prof[dim - min_bar + 2 : dim - margin])) > 3.2:
            return None

        c0, c1 = int(dim * 0.35), int(dim * 0.65)
        e_center = max(float(np.median(prof[c0:c1])), float(np.mean(prof[c0:c1])))
        if e_center < 4.5:
            return None
        blur_thresh = min(4.0, max(2.4, e_center * 0.25))

        def scan_inward(p_arr) -> int | None:
            idx = 3
            spikes = 0
            strong_seam = max(12.0, blur_thresh * 3.0)
            while idx < max_bar:
                if p_arr[idx] > blur_thresh:
                    run = int(np.sum(p_arr[idx : min(max_bar + 4, idx + 4)] > blur_thresh))
                    if run >= 3 or p_arr[idx] >= strong_seam:
                        return idx
                    spikes += 1
                    if spikes > 1:
                        return idx
                idx += 1
            return None

        left = scan_inward(prof)
        right = scan_inward(prof[::-1])
        if left is None or right is None:
            return None
        if left < min_bar or right < min_bar:
            return None
        if dim - left - right < dim * MIN_CONTENT_FRACTION:
            return None
        # Still-image blurred frames are tightly centered (reject asymmetric scenes).
        if abs(left - right) > max(12, int(dim * 0.045)):
            return None

        def snap_seam(est: int, from_left: bool) -> int:
            pos = est if from_left else (dim - est)
            lo = max(3, pos - 8)
            hi = min(dim - 4, pos + 8)
            if lo >= hi:
                return est
            sl = arr_rgb[:, lo : hi + 1].astype(np.int16)
            step = np.median(np.abs(sl[:, 1:] - sl[:, :-1]).max(axis=2), axis=0)
            peak = float(step.max())
            if peak < 6.0:
                return est
            # Pick the outermost edge reaching >=60% of the seam peak so we land
            # on the exact blur->picture boundary, not an interior edge.
            thresh = max(5.0, 0.60 * peak)
            idxs = np.flatnonzero(step >= thresh)
            chosen = int(idxs[0]) if from_left else int(idxs[-1])
            col = lo + chosen + 1
            return col if from_left else (dim - col)

        left = snap_seam(left, True)
        right = snap_seam(right, False)
        if left < min_bar or right < min_bar or dim - left - right < dim * MIN_CONTENT_FRACTION:
            return None
        if abs(left - right) > max(12, int(dim * 0.045)):
            return None

        inner_zone = prof[left + 2 : dim - right - 2]
        if not len(inner_zone):
            return None
        e_in_mean = float(np.mean(inner_zone))
        e_out_l = float(np.mean(prof[margin : max(margin + 1, left - 3)]))
        e_out_r = float(np.mean(prof[dim - right + 3 : max(dim - right + 4, dim - margin)]))
        if e_out_l > 3.0 or e_out_r > 3.0:
            return None
        if e_in_mean / max(e_out_l, 0.35) < 4.0 or e_in_mean / max(e_out_r, 0.35) < 4.0:
            return None

        # Must hold genuine macro variation (solid colour frames belong to detect_colour_bars).
        out_l = arr_luma[:, : left - 3]
        out_r = arr_luma[:, dim - right + 3 :]
        if max(float(np.std(out_l)), float(np.std(out_r))) < 2.0:
            return None

        # Ruler-straight seam step across full height/width: natural bokeh never
        # produces a straight 1-2px step spanning >=55% of the entire frame.
        def seam_step_fraction(col: int) -> float:
            c_lo = max(1, col - 2)
            c_hi = min(dim - 1, col + 2)
            sl = arr_rgb[:, c_lo : c_hi + 1].astype(np.int16)
            jump = np.abs(sl[:, 1:] - sl[:, :-1]).max(axis=(1, 2))
            return float((jump >= 10).mean())

        if seam_step_fraction(left) < 0.55 or seam_step_fraction(dim - right) < 0.55:
            return None

        # 8-strip exact alignment check (rejects organic bokeh/subject contours).
        sh_lap = lap.shape[0]
        strip_tol = max(6, int(dim * 0.012))
        l_hits: list[int] = []
        r_hits: list[int] = []
        for q in range(8):
            r0 = int(sh_lap * (0.05 + 0.1125 * q))
            r1 = int(sh_lap * (0.05 + 0.1125 * (q + 1)))
            if r1 <= r0 + 1:
                continue
            sp = np.zeros(dim, dtype=np.float32)
            sp[1:-1] = lap[r0:r1].mean(axis=0)
            sl_pos = scan_inward(sp)
            sr_pos = scan_inward(sp[::-1])
            if (
                sl_pos is not None
                and abs(sl_pos - left) <= strip_tol
                and float(np.mean(sp[margin : max(margin + 1, left - 6)])) <= 3.5
            ):
                l_hits.append(sl_pos)
            if (
                sr_pos is not None
                and abs(sr_pos - right) <= strip_tol
                and float(np.mean(sp[dim - right + 6 : max(dim - right + 7, dim - margin)])) <= 3.5
            ):
                r_hits.append(sr_pos)
        if len(l_hits) < 7 or len(r_hits) < 7:
            return None
        # All 7-8 strips must line up on one straight edge (tight spread <= 3px).
        if float(np.std(l_hits)) > 3.0 or float(np.std(r_hits)) > 3.0:
            return None
        return left, right

    lr = check_axis(1)
    if lr is not None:
        raw_bars = (0, 0, lr[0], lr[1])
    else:
        tb = check_axis(0)
        if tb is None:
            return None
        raw_bars = (tb[0], tb[1], 0, 0)

    if (ww, wh) == (w, h):
        return raw_bars
    sx = w / ww
    sy = h / wh
    est = (
        round(raw_bars[0] * sy),
        round(raw_bars[1] * sy),
        round(raw_bars[2] * sx),
        round(raw_bars[3] * sx),
    )
    return _refine_blurred_seam_native([luma], est, sx, sy, rgbs=[rgb])


def _merge_bars_monotone(floor_bars, extra_bars, width: int, height: int):
    """Per-edge max of ``floor_bars`` and ``extra_bars``, preserving ``floor_bars``
    and ``MIN_CONTENT_FRACTION``."""
    if extra_bars is None:
        return floor_bars
    if floor_bars is None:
        return extra_bars
    merged = list(floor_bars)
    # Try merging vertical then horizontal independently if combining both overflows.
    cand_v = (max(floor_bars[0], extra_bars[0]), max(floor_bars[1], extra_bars[1]))
    if height - cand_v[0] - cand_v[1] >= height * MIN_CONTENT_FRACTION:
        merged[0], merged[1] = cand_v
    cand_h = (max(floor_bars[2], extra_bars[2]), max(floor_bars[3], extra_bars[3]))
    if width - cand_h[0] - cand_h[1] >= width * MIN_CONTENT_FRACTION:
        merged[2], merged[3] = cand_h
    return tuple(merged)


def _with_colour_bars(bars, colour, width: int, height: int):
    """``bars`` widened edge by edge to ``colour``'s, where a picture is left."""
    return _merge_bars_monotone(bars, colour, width, height)


def _combined_bars(luma, *, speck=False, aggressive: bool = True, rules=_BALANCED_LOOSE):
    """Per-edge maximum of the strict and (when allowed) loose bars."""
    height, width = luma.shape[:2]
    strict = detect_borders_in_array(luma, speck=speck)
    if not aggressive:
        return strict
    loose = detect_borders_aggressive(luma, rules)
    return _merge_bars_monotone(strict, loose, width, height)


def _add_inner_bars(
    outer: tuple[int, int, int, int],
    inner: tuple[int, int, int, int] | None,
    width: int,
    height: int,
) -> tuple[int, int, int, int] | None:
    """Add inner-layer bar thicknesses onto ``outer`` while respecting ``MIN_CONTENT_FRACTION``."""
    if inner is None or not any(inner):
        return None
    nt, nb, nl, nr = (outer[i] + inner[i] for i in range(4))
    if height - nt - nb < height * MIN_CONTENT_FRACTION:
        nt, nb = outer[0], outer[1]
    if width - nl - nr < width * MIN_CONTENT_FRACTION:
        nl, nr = outer[2], outer[3]
    res = (nt, nb, nl, nr)
    return res if res != outer else None


def _level_bars(
    luma,
    *,
    speck=False,
    loose_allowed: bool = True,
    rgb=None,
    interface=(False, False),
    return_details: bool = False,
    allow_blurred: bool = True,
    skip_gradient: bool = False,
):
    """Bar tuples per aggressiveness level, ``None`` where a level declines.

    With ``rgb`` (the same frame in colour), flat bars of any other colour
    join every level: they are proven the way strict black bars are, and
    nested black/colour compound frames peel iteratively until no further
    proven layer remains. Colour bars holding ink join the aggressive level
    alone, and like every loose bar only when the human guard can run.

    Conservative is the strict pass alone; balanced combines strict with the
    balanced loose pass; aggressive takes the per-edge maximum of balanced and
    the looser level pass, so each level crops at least as much as the one
    below it by construction. The loose passes contribute only when
    ``loose_allowed`` (the human guard can run); the caller still guards the
    result before suggesting it.
    """
    import numpy as np

    height, width = luma.shape[:2]
    min_rows = max(MIN_BORDER_PIXELS, int(np.ceil(height * MIN_BORDER_FRACTION)))
    min_cols = max(MIN_BORDER_PIXELS, int(np.ceil(width * MIN_BORDER_FRACTION)))

    strict = detect_borders_in_array(luma, speck=speck)
    flat_colour = detect_colour_bars(rgb, interface=interface) if rgb is not None else None
    compound = _merge_bars_monotone(strict, flat_colour, width, height)
    has_inner_black = False
    has_inner_colour = False

    # Iteratively peel nested black <-> colour frames (e.g., white Instagram
    # mat around a black letterbox, or black letterbox around a white frame).
    if rgb is not None and compound is not None and any(compound):
        for _ in range(COLOUR_BAR_PASSES):
            ct, cb, cl, cr = compound
            ih, iw = height - ct - cb, width - cl - cr
            if ih < height * MIN_CONTENT_FRACTION or iw < width * MIN_CONTENT_FRACTION:
                break
            in_luma = luma[ct : height - cb, cl : width - cr]
            in_rgb = rgb[ct : height - cb, cl : width - cr]
            in_black = detect_borders_in_array(
                in_luma, speck=False, min_rows=min_rows, min_cols=min_cols
            )
            in_iface = (interface[0] and ct == 0, interface[1] and cb == 0)
            in_colour = detect_colour_bars(
                in_rgb, interface=in_iface, min_rows=min_rows, min_cols=min_cols
            )
            in_step = _merge_bars_monotone(in_black, in_colour, iw, ih)
            nxt = _add_inner_bars(compound, in_step, width, height)
            if nxt is None:
                break
            compound = nxt
            if in_black is not None and any(in_black):
                has_inner_black = True
            if in_colour is not None and any(in_colour):
                has_inner_colour = True

    compound_proven = compound if (has_inner_black or has_inner_colour) else flat_colour
    if has_inner_colour and flat_colour is None:
        flat_colour = compound

    if not loose_allowed:
        balanced_black = strict
        aggressive_black = strict
    else:
        # When an outer frame was peeled, measure loose black bars inside it too
        # so captioned/noisy dark bars inside a white frame are caught without
        # re-scanning already peeled flat colour rows.
        base_off = compound if (compound is not None and any(compound)) else (0, 0, 0, 0)
        if any(base_off):
            bt, bb, bl, br = base_off
            in_luma_loose = luma[bt : height - bb, bl : width - br]
            bl_in = detect_borders_aggressive(in_luma_loose, _BALANCED_LOOSE)
            al_in = detect_borders_aggressive(in_luma_loose, _AGGRESSIVE_LOOSE)
            balanced_loose = _add_inner_bars(base_off, bl_in, width, height)
            loose = _add_inner_bars(base_off, al_in, width, height)
        else:
            balanced_loose = detect_borders_aggressive(luma, _BALANCED_LOOSE)
            loose = detect_borders_aggressive(luma, _AGGRESSIVE_LOOSE)
        balanced_black = _merge_bars_monotone(strict, balanced_loose, width, height)
        aggressive_black = _merge_bars_monotone(balanced_black, loose, width, height)

    levels = {
        "conservative": compound if compound is not None else strict,
        "balanced": _merge_bars_monotone(compound, balanced_black, width, height),
        "aggressive": _merge_bars_monotone(compound, aggressive_black, width, height),
    }
    loose_colour = None
    gradient = None
    blurred = None

    if rgb is not None and loose_allowed:
        # Run loose colour and gradient scans inside any already-peeled proven
        # frame: avoids re-scanning hundreds of already-peeled flat rows while
        # still catching nested loose/gradient bars on unpeeled or inner edges.
        base_off = compound if (compound is not None and any(compound)) else (0, 0, 0, 0)
        if any(base_off):
            bt, bb, bl, br = base_off
            in_rgb = rgb[bt : height - bb, bl : width - br]
            in_luma_b = luma[bt : height - bb, bl : width - br]
            in_iface = (interface[0] and bt == 0, interface[1] and bb == 0)
            lc_in = detect_colour_bars(
                in_rgb, loose=True, interface=in_iface, min_rows=min_rows, min_cols=min_cols
            )
            loose_colour = _add_inner_bars(base_off, lc_in, width, height)
            if not skip_gradient:
                gr_in = _detect_gradient_bars(in_rgb, min_rows=min_rows, min_cols=min_cols)
                gradient = _add_inner_bars(base_off, gr_in, width, height)
            if allow_blurred and gradient is None and not skip_gradient:
                bl_img = _detect_blurred_image_bars(in_luma_b, in_rgb)
                blurred = _add_inner_bars(base_off, bl_img, width, height)
        else:
            loose_colour = detect_colour_bars(rgb, loose=True, interface=interface)
            if not skip_gradient:
                gradient = _detect_gradient_bars(rgb, min_rows=min_rows, min_cols=min_cols)
            if allow_blurred and gradient is None and not skip_gradient and levels["balanced"] is None:
                blurred = _detect_blurred_image_bars(luma, rgb)
        if loose_colour is not None:
            levels["aggressive"] = _merge_bars_monotone(
                levels["aggressive"], loose_colour, width, height
            )
        if gradient is not None:
            levels["balanced"] = _merge_bars_monotone(
                levels["balanced"], gradient, width, height
            )
            levels["aggressive"] = _merge_bars_monotone(
                levels["aggressive"], gradient, width, height
            )
        if blurred is not None:
            levels["balanced"] = _merge_bars_monotone(
                levels["balanced"], blurred, width, height
            )
            levels["aggressive"] = _merge_bars_monotone(
                levels["aggressive"], blurred, width, height
            )

    # Guarantee strict monotonicity: conservative <= balanced <= aggressive.
    levels["balanced"] = _merge_bars_monotone(
        levels["conservative"], levels["balanced"], width, height
    )
    levels["aggressive"] = _merge_bars_monotone(
        levels["balanced"], levels["aggressive"], width, height
    )
    if return_details:
        return levels, {
            "strict_black": strict,
            "flat_colour": flat_colour,
            "compound_proven": compound_proven,
            "has_black_bar": bool(strict is not None or has_inner_black),
            "loose_colour": loose_colour,
            "gradient": gradient,
            "blurred": blurred,
        }
    return levels


# --- human guard --------------------------------------------------------------
# Faces (bundled YuNet) plus bodies (bundled YOLOX, the people-score model),
# one detector set per thread. Only files with a crop suggestion are ever
# guarded, so the cost stays on the candidate pile. Any failure to start the
# guard disables the aggressive pass entirely; the strict detector's
# timidity is the fallback. (HOG body detection was tried first and fired
# dozens of frame-spanning false boxes on ordinary footage.)

_guard_local = threading.local()
_cv_pool_lock = threading.Lock()
_cv_parallel_depth = 0


@contextlib.contextmanager
def _parallel_cv_scope() -> Iterator[None]:
    """Pin OpenCV guard threads to 1 while concurrent vision stages run."""
    global _cv_parallel_depth
    with _cv_pool_lock:
        _cv_parallel_depth += 1
    try:
        yield
    finally:
        with _cv_pool_lock:
            _cv_parallel_depth = max(0, _cv_parallel_depth - 1)


def _desired_guard_cv_threads() -> int:
    """Use multi-threaded OpenCV for single-file checks; cap to 1 under parallel pools."""
    if _cv_parallel_depth > 0:
        return 1
    return min(4, max(1, os.cpu_count() or 1))


def _sync_guard_cv_threads(cv2_mod) -> None:
    desired = _desired_guard_cv_threads()
    get_t = getattr(cv2_mod, "getNumThreads", None)
    set_t = getattr(cv2_mod, "setNumThreads", None)
    if set_t is None:
        return
    try:
        if get_t is None or int(get_t()) != desired:
            set_t(desired)
    except Exception:
        pass


def _get_guard():
    """``(face_counter, people_scorer)`` for this thread, or ``None``."""
    cached = getattr(_guard_local, "guard", False)
    if cached is not False:
        if cached is not None:
            _sync_guard_cv_threads(cached[0].cv2)
        return cached
    guard = None
    try:
        from .face_detection import _YuNetFaceCounter
        from .people_score import PeopleScorer

        desired = _desired_guard_cv_threads()
        init_params = inspect.signature(_YuNetFaceCounter.__init__).parameters
        kwargs: dict = {}
        if "load_genderage" in init_params:
            kwargs["load_genderage"] = False
        if "cv_threads" in init_params:
            kwargs["cv_threads"] = desired
        counter = _YuNetFaceCounter(**kwargs)
        _sync_guard_cv_threads(counter.cv2)
        guard = (counter, PeopleScorer(cv_threads=desired))
    except Exception:
        guard = None
    _guard_local.guard = guard
    return guard


def _human_guard_available() -> bool:
    return _get_guard() is not None


def _guard_shrunk(rgb):
    """``rgb`` (a numpy frame) shrunk to the guard's working size."""
    import cv2

    height, width = rgb.shape[:2]
    longest = max(width, height)
    if longest <= GUARD_MAX_SIDE:
        return rgb
    scale = GUARD_MAX_SIDE / longest
    return cv2.resize(
        rgb,
        (max(1, round(width * scale)), max(1, round(height * scale))),
        interpolation=cv2.INTER_AREA,
    )


def _human_guard_boxes_detailed(
    rgb,
) -> list[tuple[tuple[float, float, float, float], bool, tuple[float, float, float, float]]] | None:
    """Detect faces & bodies once, returning ``[(raw_box, is_face, expanded_box), ...]``."""
    guard = _get_guard()
    if guard is None:
        return None
    counter, scorer = guard
    cv2 = counter.cv2
    try:
        frame = _guard_shrunk(rgb)
        entries: list[
            tuple[tuple[float, float, float, float], bool, tuple[float, float, float, float]]
        ] = []
        bgr = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)
        faces, candidate = counter._detect_best(bgr)
        if faces is not None and len(faces):
            cand_h, cand_w = candidate.shape[:2]
            expand_x0, expand_y0, expand_x1, expand_y1 = GUARD_FACE_EXPAND
            for face in faces:
                x, y, w, h = (float(value) for value in face[:4])
                raw = (
                    max(0.0, x / cand_w),
                    max(0.0, y / cand_h),
                    min(1.0, (x + w) / cand_w),
                    min(1.0, (y + h) / cand_h),
                )
                expanded = (
                    max(0.0, (x - expand_x0 * w) / cand_w),
                    max(0.0, (y - expand_y0 * h) / cand_h),
                    min(1.0, (x + w + expand_x1 * w) / cand_w),
                    min(1.0, (y + h + expand_y1 * h) / cand_h),
                )
                entries.append((raw, True, expanded))
        for x0, y0, x1, y1 in scorer.person_boxes(frame, threshold=GUARD_PERSON_CONFIDENCE):
            raw = (max(0.0, x0), max(0.0, y0), min(1.0, x1), min(1.0, y1))
            grow_x = GUARD_BODY_EXPAND * (x1 - x0)
            grow_y = GUARD_BODY_EXPAND * (y1 - y0)
            expanded = (
                max(0.0, x0 - grow_x),
                max(0.0, y0 - grow_y),
                min(1.0, x1 + grow_x),
                min(1.0, y1 + grow_y),
            )
            entries.append((raw, False, expanded))
        return entries
    except Exception:
        return None


def _human_guard_boxes(rgb) -> list[tuple[float, float, float, float]] | None:
    """Face and body boxes in ``rgb`` as fractions ``(x0, y0, x1, y1)``.

    ``None`` when the guard cannot run; an empty list when it ran and found
    nobody. Face boxes are expanded so hair and shoulders are kept too.
    """
    entries = _human_guard_boxes_detailed(rgb)
    if entries is None:
        return None
    return [expanded for _raw, _is_face, expanded in entries]


_DEFAULT_HUMAN_GUARD_BOXES = _human_guard_boxes


def _human_guard_boxes_pair(rgb):
    """Return ``(raw_entries, expanded_boxes)`` honoring any monkeypatch to ``_human_guard_boxes``."""
    if _human_guard_boxes is not _DEFAULT_HUMAN_GUARD_BOXES:
        boxes = _human_guard_boxes(rgb)
        if boxes is None:
            return None
        return [(box, True, box) for box in boxes], boxes
    entries = _human_guard_boxes_detailed(rgb)
    if entries is None:
        return None
    return entries, [expanded for _raw, _is_face, expanded in entries]


_DEFAULT_HUMAN_GUARD_BOXES_PAIR = _human_guard_boxes_pair


def _guarded_bars(bars, boxes, width: int, height: int):
    """Pull each bar back so no ``boxes`` person loses a pixel to the crop."""
    top, bottom, left, right = bars
    for x0, y0, x1, y1 in boxes:
        top = min(top, int(y0 * height))
        bottom = min(bottom, height - int(y1 * height + 0.999))
        left = min(left, int(x0 * width))
        right = min(right, width - int(x1 * width + 0.999))
    return (max(0, top), max(0, bottom), max(0, left), max(0, right))


def _guard_chrome_and_colour(bars, raw_entries, width: int, height: int):
    """Guard ``chrome`` and flat ``colour_bars`` against cutting into faces/people.

    A person cleanly inside a framed photo or screenshot post stays untouched,
    so intended chrome/mats still trim to the picture edge; when a raw face
    or body actually enters the cut zone, pull that edge back past the
    expanded person box so hair and face stay intact.
    """
    top, bottom, left, right = bars
    for raw, is_face, expanded in raw_entries:
        rx0, ry0, rx1, ry1 = raw
        ex0, ey0, ex1, ey1 = expanded
        # No tolerance for bodies either: a body-only person (back view, or a
        # face the detector missed) must not lose pixels to the cut zone the
        # way a face would veto. Pullback still only triggers when the raw
        # box actually enters the cut zone below.
        tol_x = 0
        tol_y = 0
        if top > 0 and int(ry0 * height) < top - tol_y:
            top = min(top, int(ey0 * height))
        if bottom > 0 and int(ry1 * height + 0.999) > height - bottom + tol_y:
            bottom = min(bottom, height - int(ey1 * height + 0.999))
        if left > 0 and int(rx0 * width) < left - tol_x:
            left = min(left, int(ex0 * width))
        if right > 0 and int(rx1 * width + 0.999) > width - right + tol_x:
            right = min(right, width - int(ex1 * width + 0.999))
    return (max(0, top), max(0, bottom), max(0, left), max(0, right))


def _subject_crosses_edge(boxes, edge_index: int, cut: int, width: int, height: int) -> bool:
    """Whether any subject box crosses the cut line of one bar edge.

    Bar tuples are ``(top, bottom, left, right)``; ``cut`` is that edge's
    thickness in pixels. A box crosses when it reaches past the line the
    crop would cut at, into the strip the bar claims.
    """
    for x0, y0, x1, y1 in boxes:
        if edge_index == 0 and int(y0 * height) < cut:
            return True
        if edge_index == 1 and int(y1 * height + 0.999) > height - cut:
            return True
        if edge_index == 2 and int(x0 * width) < cut:
            return True
        if edge_index == 3 and int(x1 * width + 0.999) > width - cut:
            return True
    return False


def _conditional_floor(guarded, floor, boxes, width: int, height: int):
    """``max(guarded, floor)`` per edge, except where a subject crosses.

    The strict floor proves a bar is flat with a hard edge, but a person
    can stand inside a proven bar (a head against a flat sky or wall). On
    an edge a detected subject actually crosses, the guarded cut wins so
    the person is never cropped into; on every other edge the floor keeps
    a detector false positive from erasing a proven bar.
    """
    if not boxes:
        return tuple(max(kept, proven) for kept, proven in zip(guarded, floor))
    return tuple(
        kept if _subject_crosses_edge(boxes, index, proven, width, height) else max(kept, proven)
        for index, (kept, proven) in enumerate(zip(guarded, floor))
    )


def _guard_floor(combined, strict, boxes, width: int, height: int):
    """Guarded bars, never below what the strict detector already proved.

    A strict bar is flat with a hard edge against the picture, so a person
    cannot be hiding in it; the guard only arbitrates the aggressive
    extension past it. This also keeps a detector false positive (HOG fires
    on some textures) from erasing a proven bar. An edge a detected subject
    actually crosses is exempt: the guarded cut wins there.
    """
    guarded = _guarded_bars(combined, boxes, width, height)
    return _conditional_floor(guarded, strict, boxes, width, height)


# Subject tightening: past the bar/chrome cut, a detected subject's expanded
# union may be grown by a margin and the empty picture around it trimmed, so
# the subject fills more of the frame. Conservative never tightens; balanced
# and aggressive use these per-side margins as shares of the union's size
# (aggressive tighter). The candidate must contain every expanded subject
# box, stay inside the picture rect, and actually gain fill, or the bar-only
# box stands.
SUBJECT_TIGHTEN_MARGINS = {
    "balanced": (0.10, 0.10, 0.10),
    "aggressive": (0.05, 0.05, 0.05),
}
SUBJECT_TIGHTEN_MAX_SHARE = 0.85
SUBJECT_TIGHTEN_MIN_FILL_GAIN = 0.10


def _subject_union_px(boxes, width: int, height: int):
    """Pixel rect ``(x0, y0, x1, y1)`` covering every subject box, or ``None``."""
    if not boxes:
        return None
    x0 = min(int(box[0] * width) for box in boxes)
    y0 = min(int(box[1] * height) for box in boxes)
    x1 = max(int(box[2] * width + 0.999) for box in boxes)
    y1 = max(int(box[3] * height + 0.999) for box in boxes)
    return (max(0, x0), max(0, y0), min(width, x1), min(height, y1))


def _tighten_cut(cut, boxes, width: int, height: int, level: str):
    """Trim empty picture around the subjects inside a bar-cut picture rect.

    ``cut`` is the bar tuple ``(top, bottom, left, right)`` the detectors
    already proved; tightening only ever moves edges inward from there,
    never back into a bar. Returns ``(cut, tightened)``; the input cut is
    returned unchanged when there is no subject, the subjects already fill
    the picture, or the tightened box would gain too little fill to matter.
    """
    margins = SUBJECT_TIGHTEN_MARGINS.get(level)
    if margins is None or not boxes:
        return cut, False
    top, bottom, left, right = cut
    px0, py0, px1, py1 = left, top, width - right, height - bottom
    subj = _subject_union_px(boxes, width, height)
    if subj is None:
        return cut, False
    sx0, sy0, sx1, sy1 = subj
    if not (px0 <= sx0 and py0 <= sy0 and sx1 <= px1 and sy1 <= py1):
        return cut, False
    picture_area = (px1 - px0) * (py1 - py0)
    subj_area = (sx1 - sx0) * (sy1 - sy0)
    if picture_area <= 0 or subj_area <= 0:
        return cut, False
    if subj_area > SUBJECT_TIGHTEN_MAX_SHARE * picture_area:
        return cut, False
    margin_x_share, margin_y_share, top_extra_share = margins
    subj_w, subj_h = sx1 - sx0, sy1 - sy0
    margin_x = int(subj_w * margin_x_share)
    margin_y = int(subj_h * margin_y_share)
    top_extra = int(subj_h * top_extra_share)
    cx0 = max(px0, sx0 - margin_x)
    cy0 = max(py0, sy0 - margin_y - top_extra)
    cx1 = min(px1, sx1 + margin_x)
    cy1 = min(py1, sy1 + margin_y)
    if cx1 - cx0 < width * MIN_CONTENT_FRACTION or cy1 - cy0 < height * MIN_CONTENT_FRACTION:
        return cut, False
    cand_area = (cx1 - cx0) * (cy1 - cy0)
    if cand_area > SUBJECT_TIGHTEN_MAX_SHARE * picture_area:
        return cut, False
    fill_gain = subj_area / cand_area - subj_area / picture_area
    if fill_gain < SUBJECT_TIGHTEN_MIN_FILL_GAIN:
        return cut, False
    return (cy0, height - cy1, cx0, width - cx1), True


def _even_shrink(left: int, top: int, right: int, bottom: int, boxes, width: int, height: int):
    """Make crop dimensions even by shrinking the side with more subject margin.

    4:2:0 encoding needs even dimensions. When one must give, the pixel comes
    off the side farther from the subjects (or the far edge when no subject
    is known), never blindly off a zero-bar frame edge. Returns ``None``
    when a subject spans the full odd dimension: no even crop can keep
    every pixel of it, so the caller must refuse (or undo) the crop.
    """
    subj = _subject_union_px(boxes, width, height) if boxes else None
    if (right - left) % 2:
        if subj is not None and subj[0] <= left and subj[2] >= right:
            return None
        if subj is not None and (subj[0] - left) > (subj[2] - right):
            left += 1
        else:
            right -= 1
    if (bottom - top) % 2:
        if subj is not None and subj[1] <= top and subj[3] >= bottom:
            return None
        if subj is not None and (subj[1] - top) > (subj[3] - bottom):
            top += 1
        else:
            bottom -= 1
    return left, top, right, bottom


def _alpha_channel(image):
    """2-D ``uint8`` alpha array if ``image`` carries transparency, else ``None``."""
    import numpy as np

    if image.mode == "P" and "transparency" in image.info:
        image = image.convert("RGBA")
    if image.mode not in ("RGBA", "LA", "PA"):
        return None
    return np.asarray(image.getchannel("A"), dtype=np.uint8)


def _see_through(image) -> bool:
    """Whether a meaningful fraction of ``image`` is translucent/transparent.

    A cut-out's empty canvas is flattened onto white to be read, which would
    make a white frame of it; a single stray pixel with alpha=254 does not
    disable colour-bar detection.
    """
    alpha = _alpha_channel(image)
    if alpha is None:
        return False
    return float((alpha < 250).mean()) >= 0.005


def _transparent_window_bars(image, *, evidence: str | None) -> tuple[int, int, int, int] | None:
    """Crop transparent drop-shadow/padding margins on macOS window screenshots.

    Requires either a soft drop-shadow ring (0 < alpha < 250) or explicit
    screenshot evidence (name/metadata), plus a solidly opaque rectangular
    window inside transparent outer edges, so cut-outs and stickers stay untouched.
    """
    import numpy as np

    alpha = _alpha_channel(image)
    if alpha is None:
        return None
    height, width = alpha.shape[:2]
    if height < 32 or width < 32:
        return None
    has_shadow = float(((alpha > 0) & (alpha < 250)).mean()) >= 0.002
    if not (has_shadow or evidence in ("name", "metadata")):
        return None
    opaque = alpha >= 245
    cols = np.flatnonzero(opaque.mean(axis=0) >= 0.25)
    rows = np.flatnonzero(opaque.mean(axis=1) >= 0.25)
    if not cols.size or not rows.size:
        return None
    left, right_end = int(cols[0]), int(cols[-1]) + 1
    top, bottom_end = int(rows[0]), int(rows[-1]) + 1
    bottom = height - bottom_end
    right = width - right_end
    min_rows = max(MIN_BORDER_PIXELS, int(np.ceil(height * MIN_BORDER_FRACTION)))
    min_cols = max(MIN_BORDER_PIXELS, int(np.ceil(width * MIN_BORDER_FRACTION)))
    top = top if top >= min_rows else 0
    bottom = bottom if bottom >= min_rows else 0
    left = left if left >= min_cols else 0
    right = right if right >= min_cols else 0
    if not (top or bottom or left or right):
        return None
    if height - top - bottom < height * MIN_CONTENT_FRACTION:
        return None
    if width - left - right < width * MIN_CONTENT_FRACTION:
        return None
    if float(opaque[top : height - bottom, left : width - right].mean()) < 0.96:
        return None
    edge_strips = (
        (top, alpha[:top], alpha[0]),
        (bottom, alpha[height - bottom :], alpha[-1]),
        (left, alpha[:, :left], alpha[:, 0]),
        (right, alpha[:, width - right :], alpha[:, -1]),
    )
    for thickness, strip, outer_line in edge_strips:
        if thickness and (float(np.median(outer_line)) > 15 or float(strip.mean()) > 120):
            return None
    return top, bottom, left, right


def _flattened(image):
    """``image`` with transparency composited onto white, as 8-bit RGB."""
    from PIL import Image

    if image.mode == "RGB":
        return image
    if image.mode in ("RGBA", "LA", "PA") or (
        image.mode == "P" and "transparency" in image.info
    ):
        rgba = image if image.mode == "RGBA" else image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    if image.mode in ("I;16", "I;16B", "I;16L", "I"):
        return Image.fromarray(_scale_integer_luma(image), mode="L").convert("RGB")
    return image.convert("RGB")


def _has_screen_capture_flag(path: Path) -> bool:
    try:
        return SCREEN_CAPTURE_XATTR in _list_xattrs(path)
    except OSError:
        return False


def _read_exif_fast(image):
    """Read EXIF without forcing an eager full-pixel PNG decode when no eXIf chunk was parsed."""
    try:
        if image.format == "PNG" and "exif" not in image.info and "Raw profile type exif" not in image.info:
            # Pillow's PngImageFile.getexif() eagerly calls self.load() to scan
            # post-IDAT chunks, decoding an entire 12MP PNG just to find no EXIF.
            # Peek raw bytes cheaply for an eXIf chunk before triggering load().
            fp = getattr(image, "fp", None)
            if fp is not None and fp.seekable():
                pos = fp.tell()
                try:
                    fp.seek(0)
                    raw = fp.read()
                finally:
                    fp.seek(pos)
                if b"eXIf" not in raw and b"tEXt" not in raw and b"iTXt" not in raw and b"zTXt" not in raw:
                    return {}
        return image.getexif()
    except Exception:
        return {}


def screenshot_evidence(path: str | Path, image, *, _exif=None) -> str | None:
    """Why ``image`` looks like a screenshot (``"name"``, ``"metadata"``,
    ``"shape"``), or ``None`` when nothing suggests one.

    ``image`` is the opened, not yet transposed source; only its header is read.
    """
    path = Path(path)
    if SCREENSHOT_NAME_PATTERN.search(path.name):
        return "name"
    if _has_screen_capture_flag(path):
        return "metadata"
    try:
        exif = _read_exif_fast(image) if _exif is None else _exif
        exif_ifd = exif.get_ifd(0x8769) if hasattr(exif, "get_ifd") else {}
    except Exception:
        exif, exif_ifd = {}, {}
    comment = exif_ifd.get(0x9286)  # UserComment: iOS writes "Screenshot"
    if isinstance(comment, bytes):
        comment = comment.decode("latin-1", "ignore")
    if isinstance(comment, str) and "screenshot" in comment.lower():
        return "metadata"
    xmp = image.info.get("xmp") or image.info.get("XML:com.adobe.xmp")
    if isinstance(xmp, str):
        xmp = xmp.encode("utf-8", "ignore")
    if isinstance(xmp, bytes) and b"screenshot" in xmp.lower():
        return "metadata"
    if exif.get(0x010F) or exif.get(0x0110):
        return None  # a camera Make or Model: a photo, not a screen
    if IOS_SCREENSHOT_NAME_PATTERN.match(path.name):
        return "name"
    width, height = image.size
    if exif.get(0x0112, 1) in (5, 6, 7, 8):
        width, height = height, width
    short_side, long_side = min(width, height), max(width, height)
    ratio = long_side / short_side if short_side > 0 else 0.0
    if height >= width * 1.3 and width in PHONE_SCREEN_WIDTHS:
        return "shape"
    if width >= height * 1.3 and height in PHONE_SCREEN_WIDTHS:
        return "shape"
    if short_side >= 320 and 1.73 <= ratio <= 2.50:
        return "shape"
    if short_side in IPAD_SHORT_SIDES and 1.30 <= ratio <= 1.55:
        return "shape"
    if width > height and width in DESKTOP_SCREEN_WIDTHS and 1.25 <= width / height <= 2.5:
        return "shape"
    return None


@dataclass
class _Rows:
    """What each row of a strip holds, as arrays indexed by row."""

    medians: object  # the row's main colour
    ink: object  # share of the row off its main colour
    strong: object  # share of the row far off its main colour
    one_colour: object  # the row is a single colour
    busy: object  # more than a few flat colours: picture
    glyph: object  # short runs of contrasting ink on one colour
    faint: object  # a little weak ink: compression ringing, a gradient's edge
    two_tone: object  # other inked rows: a pill, a field, a wide or weak shape
    runs: object  # ink runs across the row
    longest: object  # the longest ink run, as a share of the width
    span: object  # (first, last + 1) ink column, as shares of the width
    coverage: object  # share of the span within a letter's gap of ink
    centre: object  # share of the middle fifth holding strong ink
    sides: object  # (left, right): ink present in the outer 40% on that side
    far: object  # pixels off the row's main colour, by row and column
    pixels: object  # the strip itself, by row and column


def _masked_medians(pixels, mask):
    """Per-row, per-channel median of the ``pixels`` (rows × columns × 3,
    0..255) under ``mask``, by histogram; rows with nothing under the mask
    give 0."""
    import numpy as np

    count = mask.shape[0]
    if count == 0:
        return np.zeros((0, 3), dtype=np.float64)
    total = mask.sum(axis=1)
    active = np.flatnonzero(total > 0)
    if active.size == 0:
        return np.zeros((count, 3), dtype=np.float64)
    if active.size < count:
        result = np.zeros((count, 3), dtype=np.float64)
        result[active] = _masked_medians(pixels[active], mask[active])
        return result
    bins = count * 3 * 256
    lanes = (
        np.arange(count, dtype=np.int32)[:, None, None] * 3
        + np.arange(3, dtype=np.int32)[None, None, :]
    ) * 256
    flat = lanes + pixels
    flat[~mask] = bins  # a dump bin for the pixels outside the mask
    histogram = np.bincount(flat.ravel(), minlength=bins + 1)[:bins].reshape(count, 3, 256)
    cum_dtype = np.uint16 if mask.shape[1] < 65535 else np.int64
    cumulative = histogram.cumsum(axis=2, dtype=cum_dtype)
    low = ((total - 1) // 2).astype(cum_dtype)[:, None, None]
    high = (total // 2).astype(cum_dtype)[:, None, None]
    return ((cumulative <= low).sum(axis=2) + (cumulative <= high).sum(axis=2)) * 0.5


def _near_segment(pixels, doubled, base, colour):
    """Pixels of each row within the tolerance of the segment from the row's
    ``base`` colour to ``colour``: an ink and its blends with the band behind
    it, which anti-aliasing draws anywhere along that segment."""
    import numpy as np

    axis = (colour - base).astype(np.float32)
    doubled_axis = (2.0 * axis).astype(np.int32)
    dot = (
        doubled[:, :, 0] * doubled_axis[:, 0:1]
        + doubled[:, :, 1] * doubled_axis[:, 1:2]
        + doubled[:, :, 2] * doubled_axis[:, 2:3]
    )
    scale = np.maximum((axis * axis).sum(axis=1), np.float32(1.0))[:, None]
    along = np.clip(dot.astype(np.float32) * (np.float32(0.25) / scale), np.float32(0.0), np.float32(1.0))
    base_f = base.astype(np.float32)
    worst = np.abs(pixels[:, :, 0] - (base_f[:, 0:1] + along * axis[:, 0:1]))
    np.maximum(worst, np.abs(pixels[:, :, 1] - (base_f[:, 1:2] + along * axis[:, 1:2])), out=worst)
    np.maximum(worst, np.abs(pixels[:, :, 2] - (base_f[:, 2:3] + along * axis[:, 2:3])), out=worst)
    return worst <= CHROME_TOLERANCE


def _peel_colours(window, medians, far, one_colour):
    """Share of each row near its colours: the background, then the median of
    what is left (the ink), then the median of what is still left (a pill, a
    second ink). Rows of one colour are wholly near."""
    import numpy as np

    plain = np.ones(len(window))
    rows = np.flatnonzero(~one_colour)
    if rows.size == 0:
        return plain
    pixels = window[rows].astype(np.int32)  # (rows, columns, 3)
    columns = pixels.shape[1]
    base = medians[rows]  # whole or half values
    doubled = 2 * pixels - (2 * base).astype(np.int32)[:, None, :]  # exact
    off = far[rows].copy()
    near = ~off
    for _ in range(2):
        active = off.any(axis=1)
        if not active.any():
            break
        colour = _masked_medians(pixels, off)
        close = _near_segment(pixels, doubled, base, colour) & active[:, None]
        # Two inks of like weight on a row — a white clock beside a green
        # pill — pull the median to a colour that is neither. Where that left
        # most of a sparse row's ink unexplained, settle on the ink within
        # reach of the median — a real share of what is left, not a few
        # stray pixels of compression — and keep that when it explains more.
        left = off.sum(axis=1)
        unsettled = np.flatnonzero(
            active & (left <= 0.5 * columns) & ((close & off).sum(axis=1) < 0.5 * left)
        )
        if unsettled.size:
            some = pixels[unsettled]
            worst = None
            for channel in range(3):
                distance = np.abs(some[:, :, channel] - colour[unsettled, channel][:, None])
                worst = distance if worst is None else np.maximum(worst, distance)
            nearby = off[unsettled] & (worst <= CHROME_PEEL_REACH)
            settled = _masked_medians(some, nearby)
            better = _near_segment(some, doubled[unsettled], base[unsettled], settled)
            better &= (nearby.sum(axis=1) >= 0.25 * left[unsettled])[:, None]
            improved = (better & off[unsettled]).sum(axis=1) > (close[unsettled] & off[unsettled]).sum(axis=1)
            close[unsettled[improved]] = better[improved]
        near |= close
        off &= ~close
    plain[rows] = near.mean(axis=1)
    return plain


def _fast_row_medians(arr):
    """Exact per-row, per-channel median along axis=1 via np.partition (float32)."""
    import numpy as np

    cols = arr.shape[1]
    mid = cols >> 1
    if cols & 1:
        return np.partition(arr, mid, axis=1)[:, mid, :].astype(np.float32)
    part = np.partition(arr, (mid - 1, mid), axis=1)
    return np.float32(0.5) * (
        part[:, mid - 1, :].astype(np.float32) + part[:, mid, :].astype(np.float32)
    )


def _measure_rows(window) -> _Rows:
    import numpy as np

    count, columns = window.shape[:2]
    medians = _fast_row_medians(window)
    # Exact half-integer distance in int16 (4x smaller than float64 broadcast).
    doubled_med = np.rint(medians * np.float32(2.0)).astype(np.int16)
    diff2 = np.abs((window << 1) - doubled_med[:, None, :]).max(axis=2)
    distance = diff2.astype(np.float32) * np.float32(0.5)
    far = distance > CHROME_TOLERANCE
    ink = far.mean(axis=1)
    one_colour = ink <= 1.0 - CHROME_ONE_COLOUR
    plain = _peel_colours(window, medians, far, one_colour)

    # Anti-aliased downsampling can shift a dense text row's median partway
    # between ink and background (leaving >55% of the row "far" from median);
    # when an outer margin yields a cleaner peel with less ink, adopt it.
    suspect = np.flatnonzero((ink > 0.35) & ((plain < CHROME_PLAIN) | (ink > 0.55)))
    if suspect.size and columns >= 16:
        margin_w = max(4, min(16, columns // 25))
        sub_win = window[suspect]
        left_med = _fast_row_medians(sub_win[:, :margin_w])
        right_med = _fast_row_medians(sub_win[:, -margin_w:])
        for cand_med in (left_med, right_med):
            c_dm = np.rint(cand_med * np.float32(2.0)).astype(np.int16)
            cand_dist = (
                np.abs((sub_win << 1) - c_dm[:, None, :]).max(axis=2).astype(np.float32)
                * np.float32(0.5)
            )
            cand_far = cand_dist > CHROME_TOLERANCE
            cand_ink = cand_far.mean(axis=1)
            # Only rows where the margin reduces ink can ever pass ``take``;
            # skip expensive colour peeling on all busy photo rows where it does not.
            better = np.flatnonzero(cand_ink < ink[suspect])
            if better.size == 0:
                continue
            b_med = cand_med[better]
            b_far = cand_far[better]
            b_ink = cand_ink[better]
            b_one = b_ink <= 1.0 - CHROME_ONE_COLOUR
            b_plain = _peel_colours(sub_win[better], b_med, b_far, b_one)
            take = b_plain >= CHROME_PLAIN
            if take.any():
                chosen = better[take]
                rows_idx = suspect[chosen]
                medians[rows_idx] = b_med[take]
                distance[rows_idx] = cand_dist[chosen]
                far[rows_idx] = b_far[take]
                ink[rows_idx] = b_ink[take]
                one_colour[rows_idx] = b_one[take]
                plain[rows_idx] = b_plain[take]

    strong = (distance > CHROME_CONTRAST).mean(axis=1)
    inked = ink >= CHROME_INK_FRACTION
    busy = plain < CHROME_PLAIN
    # Runs of ink along each row.
    before = np.zeros_like(far)
    before[:, 1:] = far[:, :-1]
    runs = (far & ~before).sum(axis=1)
    counted = np.cumsum(far, axis=1)
    reset = np.maximum.accumulate(np.where(far, 0, counted), axis=1)
    longest = (counted - reset).max(axis=1) / columns
    first = np.argmax(far, axis=1)
    last = columns - np.argmax(far[:, ::-1], axis=1)
    span = np.stack([first, last], axis=1) / columns
    # Ink within a letter's gap of other ink: text lines fill their span.
    radius = max(2, int(columns * 0.008))
    padded = np.zeros((count, columns + 1), dtype=counted.dtype)
    padded[:, 1:] = counted
    positions = np.arange(columns)
    ahead = np.minimum(positions + radius + 1, columns)
    behind = np.maximum(positions - radius, 0)
    dilated = padded[:, ahead] - padded[:, behind]
    coverage = (dilated > 0).sum(axis=1) / np.maximum(last - first, 1)
    glyph = (
        inked
        & ~busy
        & ((ink <= 0.5) | ((ink <= 0.72) & (runs >= CHROME_TEXT_RUNS) & (longest <= CHROME_GLYPH_RUN)))
        & (longest <= CHROME_GLYPH_RUN)
        & (strong >= ink * 0.5)
    )
    faint = inked & ~busy & (ink < 0.1) & (strong < ink * 0.5)
    two_tone = inked & ~busy & ~glyph & ~faint
    fifth = distance[:, int(columns * 0.4) : int(columns * 0.6)] > CHROME_CONTRAST
    side = int(columns * 0.4)
    sides = np.stack([far[:, :side].any(axis=1), far[:, columns - side :].any(axis=1)], axis=1)
    return _Rows(
        medians, ink, strong, one_colour, busy, glyph, faint, two_tone, runs, longest, span,
        coverage, fifth.mean(axis=1), sides, far, window,
    )


def _stretches(held, gap: int) -> Iterator[tuple[int, int]]:
    """``(start, end)`` of each run of held rows; runs fewer than ``gap`` apart merge."""
    count = len(held)
    row = 0
    while row < count:
        if not held[row]:
            row += 1
            continue
        start, end = row, row + 1
        while end < count:
            if held[end]:
                end += 1
                continue
            resume = end
            while resume < count and not held[resume]:
                resume += 1
            if resume >= count or resume - end >= gap:
                break
            end = resume
        yield start, end
        row = end


@dataclass
class _Cluster:
    """A stretch of interface rows: glyphs, a pill, a hairline."""

    start: int
    end: int
    content: bool  # lines of text spanning the width
    words: bool  # holds a word: letter-sized runs of ink in close sequence
    text: bool  # lines of words of any width, such as a meme's caption
    line: bool  # a short line of letter-sized glyphs, words or not, but no page dots
    letters: int  # the height of its lines of glyphs, in rows
    left: float  # where its glyphs begin and end, as shares of the width
    right: float
    hole: float  # the widest blank between its glyphs, as a share of the width
    ink: float  # how far its ink stands off the band: a post's text, or greyed-out


def _is_dynamic_island_bar(rows, start: int, end: int, inked) -> bool:
    """Whether ``[start:end]`` holds an iPhone Dynamic Island pill flanked by status glyphs."""
    import numpy as np

    columns = rows.far.shape[1]
    gap_min = max(2, int(0.015 * columns))
    for row in inked:
        if rows.longest[row] < 0.14 or rows.runs[row] < 3:
            continue
        starts, ends = mask_runs(rows.far[row])
        if starts.size < 3:
            continue
        widths = ends - starts
        w_idx = int(np.argmax(widths))
        if w_idx == 0 or w_idx == starts.size - 1:
            continue
        pill_w = float(widths[w_idx]) / columns
        pill_mid = float(starts[w_idx] + ends[w_idx]) / (2.0 * columns)
        if not (0.14 <= pill_w <= 0.42 and 0.42 <= pill_mid <= 0.58):
            continue
        if (starts[w_idx] - ends[w_idx - 1]) < gap_min or (
            starts[w_idx + 1] - ends[w_idx]
        ) < gap_min:
            continue
        flank_widths = np.delete(widths, w_idx) / columns
        if flank_widths.size < 2 or float(flank_widths.max()) > CHROME_GLYPH_RUN:
            continue
        seg = rows.pixels[row, starts[w_idx] + 1 : max(starts[w_idx] + 2, ends[w_idx] - 1)]
        if seg.size == 0:
            continue
        pill_col = np.median(seg, axis=0)
        if float(np.dot(pill_col, (0.299, 0.587, 0.114))) > 45.0:
            continue
        if float((np.abs(seg - pill_col).max(axis=1) <= CHROME_TOLERANCE).mean()) < 0.80:
            continue
        return True
    return False


def _is_centered_clock_bar(rows, start: int, end: int, inked, height: int) -> bool:
    """Whether ``[start:end]`` holds a centered-clock status bar flanked by icons."""
    import numpy as np

    if end - start > height * 0.04 or rows.strong[inked].mean() >= 0.25:
        return False
    columns = rows.far.shape[1]
    gutter_min = max(4, int(0.06 * columns))
    c_lo, c_hi = int(0.36 * columns), int(0.64 * columns)
    for row in inked[rows.glyph[inked]]:
        starts, ends = mask_runs(rows.far[row])
        if starts.size < 4:
            continue
        in_center = (starts >= c_lo) & (ends <= c_hi)
        if int(in_center.sum()) < 3:
            continue
        c_starts, c_ends = starts[in_center], ends[in_center]
        if float(c_ends[-1] - c_starts[0]) / columns > 0.20:
            continue
        if float((c_ends - c_starts).max()) / columns > CHROME_LETTER_WIDTH:
            continue
        left_mask = ends <= c_starts[0] - gutter_min
        right_mask = starts >= c_ends[-1] + gutter_min
        if not (left_mask.any() and right_mask.any()):
            continue
        flank_w = np.concatenate((ends[left_mask] - starts[left_mask], ends[right_mask] - starts[right_mask]))
        if float(flank_w.max()) / columns > CHROME_GLYPH_RUN:
            continue
        # Only blank gutters between center block and flanks (no caption words bridging them).
        outside = ~in_center
        if (outside & ~left_mask & ~right_mask).any():
            continue
        return True
    return False


def _looks_like_a_bar(rows, start: int, end: int, height: int, edge: ChromeEdge, *,
                      center_empty: bool, pill_allowed: bool, busy_min: int,
                      words: bool = False) -> str | None:
    """How the first cluster in from the edge reads as a bar: ``"glyphs"`` (a
    clock and icons, buttons across the width), ``"pill"`` (a home indicator),
    or ``None`` when it reads as content or picture."""
    import numpy as np

    if start > height * edge.first_ink_max or end - start > height * edge.cluster_max:
        return None
    if rows.busy[start:end].sum() >= busy_min:
        return None
    inked = np.flatnonzero(rows.ink[start:end] >= CHROME_INK_FRACTION) + start
    if inked.size == 0:
        return None
    if rows.strong[inked].sum() < 0.5 * rows.ink[inked].sum():
        return None  # faint: a gradient crossing the tolerance, not glyphs
    if center_empty and _is_dynamic_island_bar(rows, start, end, inked):
        return "glyphs"
    glyphs = rows.glyph[start:end].any()
    if not glyphs:
        # A pill beside the clock keeps every row it crosses from reading as
        # glyphs by its one wide run; several marks with the widest a pill do.
        pilled = (
            rows.two_tone[start:end]
            & (rows.runs[start:end] >= CHROME_BAR_RUNS)
            & (rows.longest[start:end] <= CHROME_PILL_RUN)
        )
        glyphs = bool(pilled.any())
    if not glyphs and not pill_allowed:
        return None  # a progress bar, a shape: not a bar's clock and icons
    longest = float(np.median(rows.longest[inked]))
    if (
        rows.strong[inked].mean() >= CHROME_DENSE_INK
        and longest <= CHROME_GLYPH_RUN
        and not (edge is CHROME_SIDE and float(np.median(rows.runs[inked])) <= 12)
    ):
        return None  # a caption or a headline
    if (
        center_empty
        and rows.centre[inked].mean() > 0.02
        and not _is_centered_clock_bar(rows, start, end, inked, height)
    ):
        return None  # phone status bars keep the middle clear; captions do not
    spread = rows.sides[start:end].any(axis=0).all()
    runs = float(np.median(rows.runs[inked]))
    # Three buttons after a blank margin are a navigation bar; three shapes
    # touching the edge are drawer knobs or rounded corners. A word across
    # the row is neither: a reply field an earlier crop cut into, its words
    # between its two sides.
    bar_runs = CHROME_BAR_RUNS - 1 if start >= height * CHROME_BAR_MARGIN else CHROME_BAR_RUNS
    if glyphs and spread and (runs >= bar_runs or words):
        return "glyphs"  # a clock on one side, icons on the other; buttons across
    if not pill_allowed:
        return None
    middle = float(np.median(rows.span[inked].mean(axis=1)))
    if runs <= 2 and 0.15 <= longest <= 0.6 and 0.4 <= middle <= 0.6:
        return "pill"
    return None


def _is_dark(colour) -> bool:
    """Whether an RGB colour is as dark as a black bar."""
    import numpy as np

    return float(np.dot(colour, (0.299, 0.587, 0.114))) <= DARK_LUMA


def _marks_a_dark_band(rows, start: int, end: int, height: int, band, edge: ChromeEdge, *,
                       scale: float) -> bool:
    """Whether the first cluster on a black band is a media viewer's marks
    rather than a bar: page dots under the picture, or a counter ("3 / 20"),
    a few letters tall enough to read, close together, no wider than a
    short word. A moon, a star or a light in a night sky is one mark or too
    small; the caller still asks that the band end at the picture's edge."""
    import numpy as np

    if not _is_dark(band):
        return False
    if edge.dots and _is_dots(rows, start, end, height, scale):
        return True
    tall = end - start
    if tall < max(4, int(height * CHROME_GLYPH_ROWS)) or tall > height * edge.cluster_max:
        return False
    if int((rows.two_tone | rows.busy)[start:end].sum()) > max(2, int(0.1 * tall)):
        return False
    glyph = np.flatnonzero(rows.glyph[start:end]) + start
    if glyph.size < 0.5 * tall:
        return False
    if float(rows.span[glyph, 1].max() - rows.span[glyph, 0].min()) > CHROME_COUNTER_WIDTH:
        return False
    if float(np.median(rows.longest[glyph])) > CHROME_LETTER_WIDTH:
        return False
    return float(np.median(rows.runs[glyph])) >= 3


def _hard_edge(rows, row: int, band) -> bool:
    """Whether the picture begins at ``row`` with a straight edge across the
    width, as a letterboxed picture does: the band up to within a JPEG block
    of the row (an edge inside a block rings into the rows beside it), and
    half the width or more far off the band within a few rows. A sky that
    brightens into the scene below crosses the band's tolerance at some row,
    but not by far."""
    import numpy as np

    before = range(row - 1, max(-1, row - 1 - JPEG_BLOCK), -1)
    if not any(
        rows.one_colour[r] and float(np.abs(rows.medians[r] - band).max()) <= CHROME_TOLERANCE
        for r in before
    ):
        return False
    off = np.abs(rows.pixels[row : row + BAR_EDGE_LINES] - band).max(axis=2) >= CHROME_CONTRAST
    return bool((off.mean(axis=1) >= 0.5).any())


def _is_content(rows, start: int, end: int) -> bool:
    """Lines of text spanning the width, like a post's words beside its picture."""
    import numpy as np

    glyph = np.flatnonzero(rows.glyph[start:end]) + start
    if glyph.size == 0:
        return False
    lines = (
        (rows.runs[glyph] >= CHROME_TEXT_RUNS)
        & (rows.span[glyph, 1] - rows.span[glyph, 0] >= CHROME_TEXT_EXTENT)
        & (rows.coverage[glyph] >= CHROME_TEXT_COVERAGE)
    )
    return bool(lines.mean() >= 0.5)


def _is_line(rows, start: int, end: int, cluster_rows: int) -> bool:
    """A short line of glyphs on its own, like the last line of a paragraph:
    letters, not an avatar, reaching no farther than most of the width."""
    import numpy as np

    if end - start > cluster_rows or (rows.two_tone | rows.busy)[start:end].any():
        return False
    glyph = np.flatnonzero(rows.glyph[start:end]) + start
    if glyph.size == 0:
        return False
    extent = float((rows.span[glyph, 1] - rows.span[glyph, 0]).max())
    letters = float(np.median(rows.longest[glyph])) <= CHROME_LETTER_WIDTH
    return letters and float(np.median(rows.runs[glyph])) >= 6 and extent <= 0.6


def _is_text(rows, start: int, end: int, cluster_rows: int) -> bool:
    """Lines of letters of any width, like a meme's caption: filling their
    span as words do, which spread icons and a header's arrow and title do
    not, with no more than a couple of rows at big letters' anti-aliased
    rims reading as two-toned."""
    import numpy as np

    if end - start > cluster_rows:
        return False
    if int((rows.two_tone | rows.busy)[start:end].sum()) > max(2, int(0.05 * (end - start))):
        return False
    glyph = np.flatnonzero(rows.glyph[start:end]) + start
    if glyph.size == 0 or float(np.median(rows.longest[glyph])) > CHROME_LETTER_WIDTH:
        return False
    return bool((rows.coverage[glyph] >= CHROME_TEXT_COVERAGE).mean() >= 0.5)


def _is_dots(rows, start: int, end: int, height: int, scale: float) -> bool:
    """A carousel's page dots: a short row of two or more small round marks,
    each no wider than a dot and no farther from the next than a few dots,
    at one pitch, about the centre and within a fifth of the width, one of
    them — the current page — in another colour. Two birds, two stars or two
    boats on a flat sky stand wider than tall or farther apart; a picture's
    balls or coins, and the letters of a caption, are alike in colour.
    ``scale`` is the image pixels per sampled column."""
    import numpy as np

    if end - start > max(4, int(height * CHROME_DOTS_ROWS)):
        return False
    columns = rows.far.shape[1]
    row = start + int(np.argmax(rows.ink[start:end]))  # the dots' equators
    starts, ends = mask_runs(rows.far[row])
    marks = ends - starts >= 2  # not a stray pixel
    starts, ends = starts[marks], ends[marks]
    if starts.size < 2:
        return False
    widest = int((ends - starts).max())
    if widest > max(2, int(columns * CHROME_DOT_WIDTH)):
        return False
    extent = (ends[-1] - starts[0]) / columns
    middle = (ends[-1] + starts[0]) / 2 / columns
    if extent > CHROME_DOTS_WIDTH or not 0.4 <= middle <= 0.6:
        return False
    # Round: about as tall as the widest dot, allowing for the blur at its rim.
    tall = end - start
    if not 0.6 * widest * scale <= tall <= 1.6 * widest * scale + 6:
        return False
    # A JPEG's ringing beside a saturated dot — a mark no more than half a
    # dot wide and faint against the band — is no dot, and does not bring
    # two marks closer together.
    band = rows.medians[row]
    distance = np.abs(rows.pixels[row] - band).max(axis=1)
    strength = np.array([float(distance[first:last].max()) for first, last in zip(starts, ends)])
    solid = ((ends - starts) * 2 > widest) | (strength >= CHROME_CONTRAST)
    starts, ends = starts[solid], ends[solid]
    if starts.size < 2:
        return False
    if int((starts[1:] - ends[:-1]).max()) > 3 * widest:
        return False
    # At one pitch, though a long carousel shrinks its end dots; a word's
    # letters stand at many. Each mark's centre is the middle of its ink,
    # which a column gained or lost at its rim to compression hardly moves.
    centres = np.array([
        first + float(np.average(np.arange(last - first) + 0.5, weights=distance[first:last]))
        for first, last in zip(starts, ends)
    ])
    pitches = np.diff(centres)
    if float(pitches.max() - pitches.min()) > max(2.0, 0.15 * float(np.median(pitches))):
        return False
    # The current page in another colour: each mark's core is its pixel
    # farthest from the band.
    cores = []
    for first, last in zip(starts, ends):
        segment = rows.pixels[row, first:last]
        cores.append(segment[int(np.argmax(np.abs(segment - band).max(axis=1)))])
    cores = np.array(cores, dtype=np.float64)
    if len(cores) == 2:
        return float(np.abs(cores[0] - cores[1]).max()) > CHROME_DOT_MARK
    odd = np.abs(cores - np.median(cores, axis=0)).max(axis=1)
    marked = odd > CHROME_DOT_MARK
    return int(marked.sum()) == 1 and float(odd[~marked].max()) <= CHROME_DOT_MARK / 2


def _strip_end(
    rows, start: int, height: int, band, busy_min: int, *, ensure_measured=None
) -> int | None:
    """Where the picture begins past a gallery's filmstrip starting at row
    ``start``, or ``None`` when the rows there are no filmstrip.

    A filmstrip is a row of thumbnails — little pictures of the photos
    around the one shown — a gap of the band apart: rows each holding
    several runs of ink a thumbnail wide, with the gaps between them
    standing in the same columns down the strip. Past it, beyond the
    thumbnails' rounded tops, rows of the band (or of the current photo's
    taller thumbnail alone) set it apart from the picture, which begins at
    the first row holding more. Its band may darken toward the edge, so
    each row's band is the colour near the last one's."""
    import numpy as np

    pixels = rows.pixels
    columns = pixels.shape[1]
    reach = min(len(pixels), start + int(height * CHROME_STRIP_ROWS) + 1)
    low, high = CHROME_STRIP_TILE
    level = np.asarray(band, dtype=np.float64)
    offs, tiles, quiet = [], [], []
    for row in range(start, reach):
        line = pixels[row]
        distance = np.abs(line - level).max(axis=1)
        near = distance <= CHROME_STRIP_DRIFT
        if near.sum() >= 0.02 * columns:
            # Follow a gradient, a level or two a row; a jump is the picture.
            drifted = np.median(line[near], axis=0)
            if float(np.abs(drifted - level).max()) <= CHROME_TOLERANCE / 3:
                level = drifted
                distance = np.abs(line - level).max(axis=1)
        off = distance > CHROME_TOLERANCE
        starts, ends = mask_runs(off)
        widths = (ends - starts) / columns
        sized = (widths >= low) & (widths <= high)
        offs.append(off)
        tiles.append(int(sized.sum()) >= CHROME_STRIP_TILES and widths[sized].sum() >= 0.5 * widths.sum())
        # The band, or the current photo's taller thumbnail alone.
        quiet.append(bool(off.mean() <= 0.12 and not (widths > high).any()))
    tiles, quiet = np.array(tiles, dtype=bool), np.array(quiet, dtype=bool)
    tiled = np.flatnonzero(tiles)
    near_rows = max(3, int(height * 0.03))
    if tiled.size == 0 or tiled[0] > near_rows:
        return None
    # The rows of tiles, but for a row or two that compression or a
    # thumbnail's dark patch breaks.
    end = int(tiled[0])
    for row in tiled[1:]:
        if row - end > 3:
            break
        end = int(row)
    block = tiled[tiled <= end]
    if block.size < height * 0.02:
        return None
    if ensure_measured is not None:
        ensure_measured(start + end + 1)
    if int(rows.busy[start + int(block[0]) : start + end + 1].sum()) < busy_min:
        return None  # icons or a field, not little pictures
    # Past the thumbnails' rounded tops, the band sets the strip apart.
    gap = np.flatnonzero(quiet[end + 1 :]) + end + 1
    if gap.size == 0:
        return None
    held = np.flatnonzero(~quiet[gap[0] :]) + gap[0]
    if held.size == 0:
        return None
    # The tiles stand in columns: the gaps between them run down the strip
    # (but for a row or two of compression ringing).
    banded = (~np.array([offs[row] for row in block])).sum(axis=0)
    starts, ends = mask_runs(banded < 0.9 * block.size)
    widths = (ends - starts) / columns
    sized = (widths >= low) & (widths <= high)
    if int(sized.sum()) < CHROME_STRIP_TILES or widths[sized].sum() < 0.5 * widths.sum():
        return None
    return start + int(held[0])


def _avatar_at(rows, start: int, end: int):
    """The side (0 left, 1 right) of an avatar at a margin of the cluster's
    rows and its inner edge, as a share of the width, or ``None``: on the
    rows that keep the cluster's band (a bold name beside the avatar and a
    button can fill half a row and pull its median off it), the widest run
    of ink setting out from that margin — the picture inside a story's ring
    — is never wider than a pill and is an avatar's width on much of the
    height. A button or the end of a name at the other margin may run
    wider."""
    import numpy as np

    columns = rows.far.shape[1]
    margin = 0.15 * columns
    band = np.median(rows.medians[start:end], axis=0)
    on_band = np.abs(rows.medians[start:end] - band).max(axis=1) <= CHROME_TOLERANCE
    sides = np.zeros((2, end - start, 2))  # side, row, (first, last + 1) column
    for offset in np.flatnonzero(on_band):
        starts, ends = mask_runs(rows.far[start + offset])
        for side, near in enumerate((starts <= margin, ends >= columns - margin)):
            if near.any():
                widest = np.flatnonzero(near)[int(np.argmax((ends - starts)[near]))]
                sides[side, offset] = (starts[widest], ends[widest])
    for side, runs in enumerate(sides / columns):
        widths = runs[:, 1] - runs[:, 0]
        if float(widths.max()) <= CHROME_PILL_RUN and (
            int((widths >= 1.5 * CHROME_LETTER_WIDTH).sum()) >= 0.3 * (end - start)
        ):
            inner = runs[:, 1].max() if side == 0 else runs[widths > 0, 0].min()
            return side, float(inner)
    return None


def _beside_an_avatar(rows, start: int, end: int, cluster_rows: int) -> bool:
    """Whether a cluster taller than the cap is an author row: an avatar — a
    round picture at a margin, no wider than a pill, filling much of the
    row's height — beside the words, within half again the cap."""
    if end - start > 1.5 * cluster_rows:
        return False
    return _avatar_at(rows, start, end) is not None


def _is_interface(rows, start: int, end: int, height: int, cluster_rows: int, *,
                  words: bool, dots: bool, scale: float) -> bool:
    """Whether a cluster past the first is interface, not the picture's own
    detail: a head against a white sky, a star, a pair of legs, a boat.
    ``dots`` allows a carousel's page dots (only under the picture)."""
    import numpy as np

    if dots and _is_dots(rows, start, end, height, scale):
        return True
    if _is_content(rows, start, end) or _is_line(rows, start, end, cluster_rows):
        return True
    if not rows.glyph[start:end].any():
        # One shape on the band: a field, a button, a progress bar, a hairline.
        return end - start <= cluster_rows
    if end - start > cluster_rows and not (words and _beside_an_avatar(rows, start, end, cluster_rows)):
        # Taller than any interface element but an author row. A block of
        # words that tall, or words with a stripe through them, is a poster
        # or a sign in the picture.
        return False
    inked = np.flatnonzero((rows.glyph | rows.two_tone)[start:end]) + start
    if end - start < max(4, int(height * CHROME_GLYPH_ROWS)) and not words:
        # Shorter than an icon or a button and no word: a picture's birds or
        # boats, however many. (A story's progress bar, segments filling the
        # row, reads as one shape on the band above.)
        return False
    # Interface rows hold several glyphs — letters, icons, buttons — spread
    # across the row or forming a word, where a picture's object makes one
    # or two runs of ink and its three birds a few runs close together.
    spread = float(rows.span[inked, 1].max() - rows.span[inked, 0].min())
    if spread < CHROME_GLYPH_SPREAD and not words:
        return False
    glyphed = int((rows.runs[inked] >= CHROME_BAR_RUNS - 1).sum())
    return glyphed >= max(3, int(0.15 * inked.size))


def _has_words(rows, start: int, end: int, scale: float) -> bool:
    """Whether the cluster holds a word: on three or more rows, four or more
    letter-sized runs of ink in close sequence. A letter is no wider than the
    line is tall; four birds in a tight flock are."""
    import numpy as np

    columns = rows.far.shape[1]
    letter_gap = max(2, int(columns * CHROME_LETTER_GAP))
    letter_width = max(2, int(columns * CHROME_LETTER_WIDTH))
    worded = 0
    for row in np.flatnonzero(rows.glyph[start:end]) + start:
        starts, ends = mask_runs(rows.far[row])
        if starts.size < 4:
            continue
        letters = (ends - starts <= letter_width) & ((ends - starts) * scale <= 1.25 * (end - start))
        joined = (starts[1:] - ends[:-1] <= letter_gap) & letters[1:] & letters[:-1]
        # Four letters make three joins in a row.
        if joined.any() and np.bincount(np.cumsum(~joined)[joined]).max() >= 3:
            worded += 1
            if worded >= 3:
                return True
    return False


def _cluster(rows, start: int, end: int, height: int, cluster_rows: int, *,
             words: bool, dots: bool, scale: float) -> _Cluster:
    """A cluster of interface rows, read for whether it is the post's words."""
    import numpy as np

    dotted = dots and _is_dots(rows, start, end, height, scale)
    glyph = np.flatnonzero(rows.glyph[start:end]) + start
    marked = glyph if glyph.size else np.arange(start, end)
    # The height of its lines: the stretch of inked rows each row falls in,
    # at the median row, so an i's dot or an accent does not count as a line.
    lengths = np.array([
        last - first for first, last in _stretches(rows.ink[start:end] >= CHROME_INK_FRACTION, 1)
    ])
    letters = int(np.median(np.repeat(lengths, lengths))) if lengths.size else end - start
    inked = np.flatnonzero(rows.far[start:end].any(axis=0))
    hole = float(np.diff(inked).max() - 1) / rows.far.shape[1] if inked.size >= 2 else 0.0
    distance = np.abs(rows.pixels[start:end] - rows.medians[start:end, None, :]).max(axis=2)
    far = rows.far[start:end]
    ink = float(np.percentile(distance[far], 99)) if far.any() else 0.0
    return _Cluster(
        start, end,
        content=_is_content(rows, start, end),
        words=words,
        text=words and _is_text(rows, start, end, cluster_rows) and not dotted,
        line=_is_line(rows, start, end, cluster_rows) and not dotted,
        letters=letters,
        left=float(rows.span[marked, 0].min()),
        right=float(rows.span[marked, 1].max()),
        hole=hole,
        ink=ink,
    )


def _words_beside_avatar(rows, cluster: _Cluster, picture: int, gap: int, band,
                         height: int) -> bool:
    """Whether an author row holds the post's own words: a line under the
    name, beside the avatar, with the picture set in their column (a
    timeline post on X, Threads, Bluesky) — its side lined up with the words
    and running straight down. Over a picture reaching under the avatar,
    even one whose corner is the page's colour (a white sky, a black
    shadow), or with the name alone beside it, the row holds none."""
    import numpy as np

    if not cluster.words:
        return False
    avatar = _avatar_at(rows, cluster.start, cluster.end)
    if avatar is None or avatar[0] != 0:
        return False
    inner = avatar[1]
    columns = rows.far.shape[1]
    off = np.abs(rows.pixels[picture : picture + 8] - band).max(axis=2) > CHROME_TOLERANCE
    held = off.mean(axis=0) >= 0.5
    if not held.any() or int(np.argmax(held)) / columns < inner:
        return False
    side = int(np.argmax(held))
    first = int(np.ceil(inner * columns)) + 2
    beside = rows.far[cluster.start : cluster.end, first:]
    inked = np.flatnonzero(beside.any(axis=0))
    if inked.size == 0 or abs(first + int(inked[0]) - side) > CHROME_COLUMN_ALIGN * columns:
        return False
    # Below its rounded corner, the side of a picture set in a column runs
    # straight down; the edge of a sky or a shadow wanders.
    below = picture + max(8, int(height * 0.02))
    deep = np.abs(rows.pixels[below : below + max(16, int(height * 0.02))] - band).max(axis=2)
    deep = deep > CHROME_TOLERANCE
    if len(deep) >= 8:
        sides = np.where(deep.any(axis=1), np.argmax(deep, axis=1), columns)
        if float((np.abs(sides - side) <= 1).mean()) < 0.6:
            return False
    return len(list(_stretches(beside.any(axis=1), gap))) >= 2


def _one_paragraph(line: _Cluster, below: _Cluster) -> bool:
    """Whether the short ``line`` reads on into the text ``below`` it (the
    next cluster toward the picture): no more than a line's height apart
    and, between two short lines, of about one height — where a header's
    title stands farther off and an action row's icons stand taller. Two of
    a post's paragraphs, words of one size a blank line apart, read on too
    when they share a margin, or a centre between two short lines (text
    across the width is centred on any title); a header's back arrow and
    title, or a title and its icons, stand a wide blank apart. A post's
    paragraphs are written in one ink: the smaller, greyed-out date or time
    an app sets a blank line under its words is no paragraph of theirs."""
    tall, other = line.letters, below.letters
    gap = below.start - line.end
    alike = max(tall, other) <= 1.6 * min(tall, other)
    if below.content:
        if gap <= tall:
            return True
    elif alike and gap <= max(tall, other):
        return True
    if not (line.words and below.words and alike and gap <= 2 * max(tall, other)):
        return False
    if line.ink < CHROME_ONE_INK * below.ink and tall < other:
        return False
    if max(line.hole, below.hole) > 4 * CHROME_LETTER_GAP:
        return False
    if abs(line.left - below.left) <= 0.02:
        return True
    centred = abs((line.left + line.right) - (below.left + below.right)) / 2 <= 0.02
    return centred and not (line.content or below.content)


def _is_status_privacy_dot(rows, start: int, end: int, height: int, scale: float) -> bool:
    """A small green or orange dot above the system icons on a flat phone status bar."""
    import numpy as np

    if end > height * BAR_SPECK_ZONE:
        return False
    pixels = rows.pixels[start:end]
    strong = np.abs(pixels - rows.medians[start:end, None, :]).max(axis=2) >= CHROME_CONTRAST
    ys, xs = np.nonzero(strong)
    if not xs.size:
        return False
    columns = pixels.shape[1]
    diameter = (xs.max() - xs.min() + 1) * scale
    tall = ys.max() - ys.min() + 1
    if not (
        xs.min() > 0.57 * columns and xs.max() < 0.98 * columns
        and 0.006 * columns * scale <= diameter <= BAR_SPECK_FRACTION * columns * scale
        and 0.65 * diameter <= tall <= 1.5 * diameter
    ):
        return False
    red, green, blue = np.median(pixels[ys, xs], axis=0)
    return bool(green > blue + 55 and (green > red + 45 or red > green + 45))


def _edge_chrome(strip, height: int, edge: ChromeEdge, *, center_empty: bool,
                 certain: bool, width: int, require_picture: bool = False) -> int:
    """Rows of interface at the start of ``strip`` (rows ordered from the edge;
    columns sampled from an image ``width`` pixels wide).

    Interface is a stack of short clusters — glyphs, pills, hairlines — on
    flat bands of colour: the status bar, then whatever the app draws between
    it and the picture (a header, the row naming a post's author, a reply
    field, an action row). Every cluster has to read as interface: the first
    as a bar, the rest as several glyphs, a field, or text. A cluster that
    reads as the picture's own detail — a head against a white sky, a star, a
    boat — ends the stack before it, as does the picture itself: rows that
    stop being flat or two-toned, or a band of another colour holding nothing
    but picture. Text next to the picture (a post's words above its photo) is
    kept. When no picture lies within reach, as on a page of text, the cut
    falls at the first change of background after the first cluster, else
    halfway to the next cluster, else a margin past the bar — the last only
    when the image is a screenshot for ``certain`` (by name or metadata) or
    the bar is a home indicator. Returns 0 when the edge does not look like
    an interface bar.
    """
    import numpy as np

    limit = min(len(strip) - 2, int(height * edge.max_fraction))
    if limit < 4:
        return 0
    lookahead = int(height * CHROME_LOOKAHEAD)
    gap = max(2, int(height * 0.004))
    window_end = min(len(strip), limit + lookahead + 2)
    head_len = min(window_end, gap + 1)
    head_window = strip[:head_len].astype(np.int16)
    head_rows = _measure_rows(head_window)
    # An earlier crop may have cut through a shape — a reply field's border —
    # that fills the edge row or more; the band is the first plain row past it.
    plain = np.flatnonzero(head_rows.one_colour)
    if head_rows.ink[0] > 1.0 - CHROME_EDGE_FLAT and not plain.size:
        return 0  # the picture runs to the edge; anything there is drawn over it
    raw_window = strip[:window_end]
    window = raw_window.astype(np.int16)
    count = len(window)
    cols = window.shape[1]

    # Grow measured rows lazily in chunks on demand so stretches deep inside a
    # photo (after the status bar or flat frame ends) are never measured.
    if head_len == window_end:
        rows = head_rows
        measured_to = window_end

        def ensure_measured(stop: int) -> None:
            return
    else:
        measured_to = head_len
        rows = _Rows(
            medians=np.empty((count, 3), dtype=np.float32),
            ink=np.empty(count, dtype=np.float64),
            strong=np.empty(count, dtype=np.float64),
            one_colour=np.empty(count, dtype=bool),
            busy=np.empty(count, dtype=bool),
            glyph=np.empty(count, dtype=bool),
            faint=np.empty(count, dtype=bool),
            two_tone=np.empty(count, dtype=bool),
            runs=np.empty(count, dtype=head_rows.runs.dtype),
            longest=np.empty(count, dtype=np.float64),
            span=np.empty((count, 2), dtype=np.float64),
            coverage=np.empty(count, dtype=np.float64),
            centre=np.empty(count, dtype=np.float64),
            sides=np.empty((count, 2), dtype=bool),
            far=np.empty((count, cols), dtype=bool),
            pixels=window,
        )

        def _copy_rows(dst: _Rows, src_rows: _Rows, a: int, b: int) -> None:
            dst.medians[a:b] = src_rows.medians
            dst.ink[a:b] = src_rows.ink
            dst.strong[a:b] = src_rows.strong
            dst.one_colour[a:b] = src_rows.one_colour
            dst.busy[a:b] = src_rows.busy
            dst.glyph[a:b] = src_rows.glyph
            dst.faint[a:b] = src_rows.faint
            dst.two_tone[a:b] = src_rows.two_tone
            dst.runs[a:b] = src_rows.runs
            dst.longest[a:b] = src_rows.longest
            dst.span[a:b] = src_rows.span
            dst.coverage[a:b] = src_rows.coverage
            dst.centre[a:b] = src_rows.centre
            dst.sides[a:b] = src_rows.sides
            dst.far[a:b] = src_rows.far

        _copy_rows(rows, head_rows, 0, head_len)

        def ensure_measured(stop: int, *, skip_flat_until: int = 0) -> None:
            nonlocal measured_to
            target = min(count, stop)
            if target <= measured_to:
                return
            # Fast-fill provably flat ~held band rows prior to a stretch without
            # invoking _measure_rows on hundreds of solid-frame rows (leaving
            # JPEG_BLOCK + 2 real measured rows right before the stretch for
            # steps() and _hard_edge()).
            flat_stop = min(target, skip_flat_until - JPEG_BLOCK - 2)
            if flat_stop > measured_to:
                a, b = measured_to, flat_stop
                rows.medians[a:b] = band
                rows.ink[a:b] = 0.0
                rows.strong[a:b] = 0.0
                rows.one_colour[a:b] = True
                rows.busy[a:b] = False
                rows.glyph[a:b] = False
                rows.faint[a:b] = False
                rows.two_tone[a:b] = False
                rows.runs[a:b] = 0
                rows.longest[a:b] = 0.0
                rows.span[a:b] = 0.0
                rows.coverage[a:b] = 0.0
                rows.centre[a:b] = 0.0
                rows.sides[a:b] = False
                rows.far[a:b] = False
                measured_to = b
            if target <= measured_to:
                return
            # Align up in small chunks to amortize numpy dispatch while keeping
            # wasted photo rows tiny.
            chunk_end = min(count, max(target, measured_to + 64))
            chunk = _measure_rows(window[measured_to:chunk_end])
            _copy_rows(rows, chunk, measured_to, chunk_end)
            measured_to = chunk_end
    band_min = max(3, int(height * 0.003))
    busy_min = max(3, int(height * CHROME_BUSY_ROWS))
    cluster_rows = int(height * edge.cluster_max)
    scale = width / window.shape[1]

    def steps(row: int) -> bool:
        """The background jumps at ``row`` rather than drifting past the tolerance."""
        ensure_measured(row + 2)
        before = rows.medians[max(row - 2, 0)]
        after = rows.medians[min(row + 1, count - 1)]
        return float(np.abs(after - before).max()) > CHROME_TOLERANCE

    band = rows.medians[int(plain[0])] if plain.size else rows.medians[0]
    position = 0  # the band holds from this row on
    clusters: list[_Cluster] = []
    first_kind = None
    skipped_privacy_dot = False
    separators: list[int] = []  # rows where the background changes, after the first cluster
    switches: list[int] = []  # band changes the walk carried on through
    settled = 0  # clusters found before the latest band change
    picture = None
    tight = None  # a caption set within the walk's gap of its photo
    flat_top = False  # the picture announced itself with a band of its own colour
    ended = False
    while picture is None and not ended:
        ended = True
        if raw_window.dtype == np.uint8 and (band == np.floor(band)).all():
            held = (~_rgb_near_mask(raw_window[position:], band.astype(np.int16), CHROME_TOLERANCE)).mean(axis=1)
        else:
            held = (np.abs(window[position:] - band).max(axis=2) > CHROME_TOLERANCE).mean(axis=1)
        held = held >= CHROME_INK_FRACTION
        for start, end in _stretches(held, gap):
            start += position
            end += position
            if start > limit:
                break
            look_stop = min(end, start + lookahead)
            look = slice(start, look_stop)
            # Probe only a small prefix first when a stretch spans deep into the
            # photo; if the picture's busy rows already appear cleanly inside the
            # prefix, we never need to measure hundreds of trailing photo rows.
            prefix_stop = min(
                look_stop, start + max(64, gap + band_min + busy_min + 16)
            )
            ensure_measured(prefix_stop + 2, skip_flat_until=start)
            # Determine if a plain band of another colour leads this stretch.
            other_pre = rows.one_colour[start:prefix_stop] & (
                np.abs(rows.medians[start:prefix_stop] - band).max(axis=1) > CHROME_TOLERANCE
            )
            offset = 0
            while offset < min(gap, len(other_pre) - 1) and not other_pre[offset] and (
                rows.faint[start + offset] or rows.one_colour[start + offset]
            ):
                offset += 1
            if other_pre[offset:].all() and prefix_stop < end:
                # The new-colour band continues past the prefix; measure full stretch.
                ensure_measured(max(end, look_stop) + 2)
                other = rows.one_colour[start:end] & (
                    np.abs(rows.medians[start:end] - band).max(axis=1) > CHROME_TOLERANCE
                )
                lead = len(other) - offset if other[offset:].all() else int(np.argmin(other[offset:]))
            else:
                lead = (
                    len(other_pre) - offset
                    if other_pre[offset:].all()
                    else int(np.argmin(other_pre[offset:]))
                )
                other = other_pre
            if lead >= band_min:
                change = start + offset
                if int(rows.busy[start:prefix_stop].sum()) >= busy_min:
                    picture = change  # the picture's own flat top
                    flat_top = True
                    break
                ensure_measured(look_stop + 2)
                other = rows.one_colour[start : max(end, look_stop)] & (
                    np.abs(rows.medians[start : max(end, look_stop)] - band).max(axis=1)
                    > CHROME_TOLERANCE
                ) if measured_to >= end else other_pre
                jump = bool(other.any()) and steps(start + int(np.argmax(other)))
                if clusters and jump:
                    separators.append(start + int(np.argmax(other)))
                if rows.busy[look].sum() >= busy_min:
                    picture = change  # the picture's own flat top
                    flat_top = True
                elif jump and rows.glyph[change + lead : look.stop].any():
                    # More interface in a new colour — an app bar under the
                    # status bar, a page under a dark bar. Carry on in it.
                    band = np.median(window[change : change + lead].reshape(-1, 3), axis=0)
                    position = change + lead
                    switches.append(change)
                    settled = len(clusters)
                    ended = False
                # Else a plain band — a desktop, an empty page — or a
                # gradient ends the stack.
                break
            # Fast-path: busy photo begins right inside prefix. For CHROME_BOTTOM
            # (edge.strip=True), _strip_end scans raw pixels first and only requests
            # more measured rows if thumbnail tiles are actually present.
            busy_pre = int(rows.busy[start:prefix_stop].sum())
            if busy_pre >= busy_min:
                if clusters and bool(other_pre.any()):
                    first_other = start + int(np.argmax(other_pre))
                    if steps(first_other):
                        separators.append(first_other)
                busy = busy_pre
                two_tone = int(rows.two_tone[start:prefix_stop].sum())
                anchor_stop = prefix_stop
            else:
                ensure_measured(look_stop + 2)
                if end > look_stop and int(rows.busy[look].sum()) < busy_min and int(rows.two_tone[look].sum()) <= cluster_rows:
                    ensure_measured(end + 2)
                other = rows.one_colour[start : min(end, measured_to)] & (
                    np.abs(rows.medians[start : min(end, measured_to)] - band).max(axis=1)
                    > CHROME_TOLERANCE
                )
                jump = bool(other.any()) and steps(start + int(np.argmax(other)))
                if clusters and jump:
                    separators.append(start + int(np.argmax(other)))
                busy = int(rows.busy[look].sum())
                two_tone = int(rows.two_tone[look].sum())
                anchor_stop = look_stop
            if edge.strip and busy >= busy_min and (clusters or start <= height * edge.first_ink_max):
                # A gallery's filmstrip of the photos around this one is
                # interface, however busy its thumbnails; the picture
                # begins past it.
                beyond = _strip_end(
                    rows, start, height, band, busy_min, ensure_measured=ensure_measured
                )
                if beyond is not None:
                    clusters.append(_Cluster(
                        start, beyond, content=False, words=False, text=False, line=False,
                        letters=beyond - start, left=0.0, right=1.0, hole=0.0, ink=0.0,
                    ))
                    first_kind = first_kind or "strip"
                    picture = beyond
                    break
            if busy >= busy_min or two_tone > cluster_rows:
                # The picture starts at its first solid row. Glyphs sitting
                # on it across a gap belong to the interface, and faint rows
                # of compression ringing to the band; glyphs touching the
                # texture are the picture's own outline (a bottle's neck).
                anchor = rows.busy if busy >= busy_min else rows.two_tone
                solid = start + int(np.argmax(anchor[start:anchor_stop]))
                while solid > start and held[solid - 1 - position] and not rows.faint[solid - 1]:
                    solid -= 1
                skip = 0
                while skip < min(cluster_rows, solid - start) and (
                    rows.glyph[start + skip]
                    or rows.faint[start + skip]
                    or (rows.one_colour[start + skip] and not other[skip])
                ):
                    skip += 1
                picture = start + skip
                # A caption set within the gap of its photo is still the
                # post's words for the keep below to weigh. Words there that
                # read as no caption — a collage's labels spread over its
                # photos, a credit line across the row — are left out of the
                # weighing, so the post's words beyond them are still kept.
                glyphs = np.flatnonzero(rows.glyph[start:picture])
                if clusters and glyphs.size:
                    last = start + int(glyphs[-1]) + 1
                    if _has_words(rows, start, last, scale):
                        caption = _cluster(
                            rows, start, last, height, cluster_rows,
                            words=True, dots=edge.dots, scale=scale,
                        )
                        if caption.content or caption.text or caption.line:
                            tight = caption
                            clusters.append(tight)
                break
            ensure_measured(end + 2)
            if not clusters:
                inked = rows.glyph[start:end] | rows.two_tone[start:end]
                if not inked.any():
                    continue  # a hairline before the first cluster
                first_kind = _looks_like_a_bar(
                    rows, start, end, height, edge,
                    center_empty=center_empty, pill_allowed=edge.pill, busy_min=busy_min,
                    # A reply field's words, on a story viewer's black surround.
                    words=_is_dark(band) and _has_words(rows, start, end, scale),
                )
                if (
                    first_kind is None and not skipped_privacy_dot and center_empty
                    and _is_status_privacy_dot(rows, start, end, height, scale)
                ):
                    # The dot can precede the clock by a few rows. Only a
                    # recognizable status bar after it may establish the cut.
                    skipped_privacy_dot = True
                    continue
                if first_kind is None and not skipped_privacy_dot and _marks_a_dark_band(
                    rows, start, end, height, band, edge, scale=scale
                ):
                    first_kind = "marks"
                if first_kind is None:
                    return 0
                later = other.copy()
                later[: int(np.argmax(inked)) + 1] = False
                if later.any() and steps(start + int(np.argmax(later))):
                    separators.append(start + int(np.argmax(later)))
            words = _has_words(rows, start, end, scale)
            if clusters and not _is_interface(
                rows, start, end, height, cluster_rows, words=words, dots=edge.dots, scale=scale
            ):
                # The picture's own detail ends the stack: cut at the change
                # of background before it when there is one, else at it.
                between = [row for row in separators if clusters[-1].end <= row < start]
                picture = between[0] if between else start
                break
            clusters.append(_cluster(
                rows, start, end, height, cluster_rows, words=words, dots=edge.dots, scale=scale,
            ))
    if not clusters:
        return 0
    if require_picture and picture is None and not separators:
        return 0
    if require_picture and not certain and len(clusters) < 2 and first_kind != "pill":
        return 0
    # The picture rose out of the band the walk switched into. Unless a word
    # of interface stood in that band, the band was the picture's own flat
    # top — a sky with birds, a meme's caption band — and the switch its
    # edge. A caption set tight against the photo is the picture's own.
    if picture is not None and switches and not flat_top and not any(
        cluster.content or cluster.words for cluster in clusters[settled:] if cluster is not tight
    ):
        picture = switches[-1]
        if settled:
            del clusters[settled:]  # the sky's own birds, not words to keep

    # A media viewer's black band holds its marks and nothing else, and ends
    # at the picture's straight edge.
    if first_kind == "marks" and not (
        picture is not None and len(clusters) == 1 and not switches
        and _hard_edge(rows, picture, band)
    ):
        return 0

    first = clusters[0]
    if picture is not None:
        cut = picture
        index = len(clusters) - 1
        kept = None
        authored = False
        # The post's words beside its picture are kept: lines spanning the
        # width and lines of words reading on as one paragraph (a meme's
        # caption, a short tweet, a poem's lines) — though not a header's
        # title or an action row a line apart from them, and not a lone line
        # right after the bar, which goes with it. A short line of marks
        # right next to the picture is its own, words or not: boats on its
        # white fog, birds in its sky. A timeline post's first line beside
        # the avatar keeps the author row with it, as a cut between would
        # cut the avatar.
        while index >= 1:
            cluster = clusters[index]
            if cluster.content or (
                cluster.text and (kept is None or _one_paragraph(cluster, kept))
            ) or (cluster.line and kept is None):
                kept = cluster
                index -= 1
                continue
            if _words_beside_avatar(rows, cluster, picture, gap, band, height):
                kept = cluster
                index -= 1
                authored = True
            break
        if (
            kept is not None and index == 0 and len(clusters) == 2
            and not kept.content and not authored
        ):
            kept = None
        if kept is not None:
            previous = clusters[index]
            between = [row for row in separators if previous.end <= row < kept.start]
            cut = between[0] if between else (previous.end + kept.start) // 2
    elif separators:
        cut = separators[0]
    elif len(clusters) > 1:
        cut = (first.end + clusters[1].start) // 2  # halfway to the first text below
    elif certain or first_kind == "pill":
        cut = min(first.end + first.start, limit)  # a margin like the one above the glyphs
    else:
        return 0  # one row of glyphs alone does not make a photo a screenshot
    if cut < height * CHROME_MIN_FRACTION or cut > limit:
        return 0
    return int(cut)


CHROME_SIDE = ChromeEdge(
    max_fraction=0.25, first_ink_max=0.07, cluster_max=0.08, pill=True, dots=False,
    strip=False,
)


def _chrome_strip(rgb_image, width: int, height: int):
    """Anti-aliased horizontal downsampling of an RGB Pillow image to ``CHROME_SAMPLE_COLUMNS``."""
    import numpy as np
    from PIL import Image

    if width > CHROME_SAMPLE_COLUMNS:
        return np.asarray(
            rgb_image.resize((CHROME_SAMPLE_COLUMNS, height), Image.Resampling.BILINEAR)
        )
    return np.asarray(rgb_image)


def _chrome_edge_result(
    rgb_image,
    width: int,
    height: int,
    edge: ChromeEdge,
    *,
    reverse: bool,
    center_empty: bool,
    certain: bool,
    require_picture: bool = False,
) -> int:
    """Measure one edge without resizing the middle of the image.

    Because horizontal resampling keeps row count unchanged, cropping just the
    edge's head rows first (and then its window) yields identical pixels to
    resizing the whole image while skipping >95% of resize work on clean photos.
    """
    import numpy as np

    limit = min(height - 2, int(height * edge.max_fraction))
    if limit < 4:
        return 0
    lookahead = int(height * CHROME_LOOKAHEAD)
    gap = max(2, int(height * 0.004))
    window_end = min(height, limit + lookahead + 2)
    head_len = min(window_end, gap + 1)

    def crop_strip(rows_n: int):
        box = (0, height - rows_n, width, height) if reverse else (0, 0, width, rows_n)
        sub = rgb_image.crop(box)
        arr = _chrome_strip(sub, width, rows_n)
        return arr[::-1] if reverse else arr

    if head_len < window_end and width > CHROME_SAMPLE_COLUMNS:
        head_arr = crop_strip(head_len)
        head_rows = _measure_rows(head_arr.astype(np.int16))
        if head_rows.ink[0] > 1.0 - CHROME_EDGE_FLAT and not np.flatnonzero(head_rows.one_colour).size:
            return 0
    strip = crop_strip(window_end)
    return _edge_chrome(
        strip,
        height,
        edge,
        center_empty=center_empty,
        certain=certain,
        width=width,
        require_picture=require_picture,
    )


def detect_screenshot_chrome(
    image,
    *,
    certain: bool = True,
    edges: tuple[str, ...] | None = None,
) -> tuple[int, int, int, int]:
    """Rows/columns of interface bar ``(top, bottom, left, right)`` on an upright screenshot.

    ``certain`` says the image is known to be a screenshot, by name or
    metadata, rather than merely shaped like one; a lone bar with nothing
    in reach below it is then enough for a cut. Left/right edges are checked
    on landscape images (landscape phone screenshots, desktop sidebars/docks)
    with picture-boundary confirmation.
    """
    from PIL import Image

    flat_rgb = _flattened(image)
    width, height = flat_rgb.size
    if height < 64 or width < 64:
        return 0, 0, 0, 0
    portrait = height >= width * 1.3
    want = set(edges) if edges is not None else None
    top = (
        _chrome_edge_result(
            flat_rgb, width, height, CHROME_TOP,
            reverse=False, center_empty=portrait, certain=certain,
        )
        if (want is None or "top" in want)
        else 0
    )
    bottom = (
        _chrome_edge_result(
            flat_rgb, width, height, CHROME_BOTTOM,
            reverse=True, center_empty=False, certain=certain,
        )
        if (want is None or "bottom" in want)
        else 0
    )
    short_s, long_s = min(width, height), max(width, height)
    ratio_s = long_s / short_s if short_s > 0 else 0.0
    phone_or_tablet = (
        portrait
        or ((width >= height * 1.90 or height in PHONE_SCREEN_WIDTHS) and height >= 240)
        or (short_s in IPAD_SHORT_SIDES and 1.25 <= ratio_s <= 1.55)
        or (certain and 1.25 <= ratio_s <= 2.50)
    )
    if phone_or_tablet and (want is None or "top" in want or "bottom" in want):
        ext_top, ext_bottom = extend_phone_chrome(flat_rgb, top, bottom, certain=certain)
        if want is None or "top" in want:
            top = ext_top
        if want is None or "bottom" in want:
            bottom = ext_bottom
    if height - top - bottom < height * MIN_CONTENT_FRACTION:
        top = bottom = 0

    left = right = 0
    inner_h = height - top - bottom
    if width > height and inner_h >= 64 and (want is None or "left" in want or "right" in want):
        def side_edge(reverse: bool) -> int:
            import numpy as np

            limit = min(width - 2, int(width * CHROME_SIDE.max_fraction))
            if limit < 4:
                return 0
            lookahead = int(width * CHROME_LOOKAHEAD)
            gap = max(2, int(width * 0.004))
            window_end = min(width, limit + lookahead + 2)
            head_len = min(window_end, gap + 1)

            def crop_side_strip(cols_n: int):
                box = (
                    (width - cols_n, top, width, height - bottom)
                    if reverse
                    else (0, top, cols_n, height - bottom)
                )
                sub = flat_rgb.crop(box).transpose(Image.Transpose.TRANSPOSE)
                arr = _chrome_strip(sub, inner_h, cols_n)
                return arr[::-1] if reverse else arr

            if head_len < window_end and inner_h > CHROME_SAMPLE_COLUMNS:
                head_arr = crop_side_strip(head_len)
                head_rows = _measure_rows(head_arr.astype(np.int16))
                if (
                    head_rows.ink[0] > 1.0 - CHROME_EDGE_FLAT
                    and not np.flatnonzero(head_rows.one_colour).size
                ):
                    return 0
            strip = crop_side_strip(window_end)
            return _edge_chrome(
                strip,
                width,
                CHROME_SIDE,
                center_empty=False,
                certain=certain,
                width=inner_h,
                require_picture=True,
            )

        left = side_edge(False) if (want is None or "left" in want) else 0
        right = side_edge(True) if (want is None or "right" in want) else 0
        if width - left - right < width * MIN_CONTENT_FRACTION:
            left = right = 0
    return top, bottom, left, right


def _has_candidate_edge(rgb_or_luma) -> bool:
    """Fast progressive peek of the outer 16 lines per edge to short-circuit clean photos."""
    import numpy as np

    height, width = rgb_or_luma.shape[:2]
    if height < 8 or width < 8:
        return False
    is_rgb = rgb_or_luma.ndim == 3
    min_rows = max(MIN_BORDER_PIXELS, int(np.ceil(height * MIN_BORDER_FRACTION)))
    min_cols = max(MIN_BORDER_PIXELS, int(np.ceil(width * MIN_BORDER_FRACTION)))
    reach_v = min(height, max(16, min_rows + 8))
    reach_h = min(width, max(16, min_cols + 8))

    def edge_looks_flat(strip) -> bool:
        across = strip.shape[1]
        margin = max(6, int(across * 0.08))
        # Peek row 0, middle slice of row 0 (for rounded corners), and interior lines
        # past any thin hairline.
        for idx in (0, min(len(strip) - 1, 2), min(len(strip) - 1, 4), min(len(strip) - 1, 6)):
            line = strip[idx]
            if is_rgb:
                med = _fast_median_rgb(line).astype(np.int16)
                near = _rgb_near_mask(line, med, AGGRESSIVE_LEVEL_TOLERANCE)
            else:
                med = _fast_median_1d(line)
                near = _luma_near_mask(line, med, AGGRESSIVE_LEVEL_TOLERANCE)
            if float(near.mean()) >= 0.65:
                return True
            if across >= margin * 3:
                mid = line[margin : across - margin]
                if is_rgb:
                    mid_med = _fast_median_rgb(mid).astype(np.int16)
                    mid_near = _rgb_near_mask(mid, mid_med, BAR_TOLERANCE)
                else:
                    mid_med = _fast_median_1d(mid)
                    mid_near = _luma_near_mask(mid, mid_med, BAR_TOLERANCE)
                if float(mid_near.mean()) >= 0.85:
                    return True
        return False

    t_view = rgb_or_luma.transpose(1, 0, 2) if is_rgb else rgb_or_luma.T
    if any((
        edge_looks_flat(rgb_or_luma[:reach_v]),
        edge_looks_flat(rgb_or_luma[::-1][:reach_v]),
        edge_looks_flat(t_view[:reach_h]),
        edge_looks_flat(t_view[::-1][:reach_h]),
    )):
        return True
    # Bilateral smooth outer lines (blurred pillarbox/letterbox or vignetted
    # story gradients vary along an edge so single-median flatness rejects them,
    # but both opposing outer lines are locally smooth).
    def line_smooth(line) -> bool:
        a = line.astype(np.int16)
        return float(np.abs(a[1:] - a[:-1]).mean()) <= 2.6

    if line_smooth(rgb_or_luma[0]) and line_smooth(rgb_or_luma[height - 1]):
        return True
    return bool(line_smooth(t_view[0]) and line_smooth(t_view[width - 1]))


def _build_provenance(
    *,
    has_chrome: bool,
    strict_black,
    flat_colour,
    loose_colour,
    gradient,
    bars,
    human_guarded: bool,
    has_black_bar: bool = False,
    blurred=None,
    subject_tightened: bool = False,
) -> tuple[str, ...]:
    """Ordered unique provenance tags explaining a CropBox."""
    tags: list[str] = []
    if has_chrome:
        tags.append("chrome")
    if flat_colour is not None or loose_colour is not None or gradient is not None:
        tags.append("colour_bar")
    if blurred is not None and any(blurred):
        tags.append("blurred_bar")
    if strict_black is not None or has_black_bar or (
        bars is not None
        and any(bars)
        and flat_colour is None
        and loose_colour is None
        and gradient is None
        and not (blurred is not None and any(blurred))
    ):
        tags.append("black_bar")
    if not tags and bars is not None and any(bars):
        tags.append("black_bar")
    if human_guarded:
        tags.append("human_guarded")
    if subject_tightened:
        tags.append("subject_tightened")
    return tuple(dict.fromkeys(tags))


def _boxes_for(
    upright,
    *,
    chrome: tuple[int, ...] = (0, 0, 0, 0),
    speck: bool = False,
    evidence: str | None = None,
) -> dict[str, CropBox | None]:
    """Combine interface bars with black/colour/gradient bars inside them, one box per level.

    Strict black bars remain in ``proven``, while ``chrome`` and ``colour_bars``
    cuts are checked against the Human Guard so false-positive cuts into faces
    or people are pulled back while screenshots of people inside a post still
    trim cleanly up to the picture edge. Lazy-initializes and runs the human
    guard only when bars or chrome are actually detected.
    """
    import numpy as np

    width, height = upright.size
    if len(chrome) == 2:
        chrome_4 = (chrome[0], chrome[1], 0, 0)
    else:
        chrome_4 = (chrome[0], chrome[1], chrome[2], chrome[3])
    see_through = _see_through(upright)

    if not any(chrome_4) and see_through:
        win = _transparent_window_bars(upright, evidence=evidence)
        if win is not None:
            w_top, w_bottom, w_left, w_right = win
            if not _human_guard_available():
                # Fail closed like every other unchecked pass: a transparent
                # window cut with no person check at all is not suggested.
                return {name: None for name in CROP_LEVELS}
            guard_data = _human_guard_boxes_pair(np.asarray(_flattened(upright)))
            guarded = False
            if guard_data and guard_data[0]:
                g_win = _guard_chrome_and_colour(win, guard_data[0], width, height)
                guarded = g_win != win
                w_top, w_bottom, w_left, w_right = g_win
            if not (w_top or w_bottom or w_left or w_right):
                return {name: None for name in CROP_LEVELS}
            if height - w_top - w_bottom < height * MIN_CONTENT_FRACTION:
                return {name: None for name in CROP_LEVELS}
            if width - w_left - w_right < width * MIN_CONTENT_FRACTION:
                return {name: None for name in CROP_LEVELS}
            prov = ("chrome", "human_guarded") if guarded else ("chrome",)
            box = CropBox(
                left=w_left, top=w_top, right=width - w_right, bottom=height - w_bottom,
                width=width, height=height, provenance=prov,
            )
            return {name: (box if box.is_valid() else None) for name in CROP_LEVELS}

    if see_through:
        luma_full = _luma(upright)
        if not any(chrome_4) and not _has_candidate_edge(luma_full):
            return {name: None for name in CROP_LEVELS}
        rgb_full = np.asarray(_flattened(upright))
    else:
        rgb_full = np.asarray(_flattened(upright))
        if not any(chrome_4) and not _has_candidate_edge(rgb_full):
            return {name: None for name in CROP_LEVELS}
        luma_full = _rgb_to_luma(rgb_full)

    def measure_inside(c_tuple):
        ct, cb, cl, cr = c_tuple
        l_in = luma_full[ct : height - cb, cl : width - cr]
        r_in = None if see_through else rgb_full[ct : height - cb, cl : width - cr]
        sp = (speck and not ct, speck and not cb)
        return _level_bars(
            l_in,
            speck=sp,
            loose_allowed=True,
            rgb=r_in,
            interface=(bool(ct), bool(cb)),
            return_details=True,
        )

    levels, details = measure_inside(chrome_4)
    if not any(chrome_4) and levels["aggressive"] is None:
        return {name: None for name in CROP_LEVELS}

    # Every candidate is guarded, including pure strict ones: a strict bar
    # can still swallow a thin subject in its first picture lines (JPEG
    # ringing past a hard edge), and only the guard can pull that edge back.
    # Clean photos never reach here (the candidate-edge gate above), so the
    # detector cost stays on the candidate pile.
    guard_data = _human_guard_boxes_pair(rgb_full) if _human_guard_available() else None
    guard_unavailable = guard_data is None
    if guard_unavailable:
        # Guard unavailable: only the strict black pass on the whole frame
        # may contribute. Flat-colour/compound merges and the chrome cut
        # would otherwise survive with no person check at all, so drop
        # everything beyond strict_black (fail closed, as the loose passes
        # already do).
        strict_fallback = detect_borders_in_array(luma_full, speck=speck) or (0, 0, 0, 0)
        levels = {name: strict_fallback for name in CROP_LEVELS}
        details = {
            **details,
            "strict_black": strict_fallback if any(strict_fallback) else None,
            "flat_colour": None,
            "compound_proven": None,
            "blurred": None,
            "loose_colour": None,
            "gradient": None,
        }
        chrome_4 = (0, 0, 0, 0)
        raw_entries: list = []
        expanded_boxes: list = []
        raw_boxes: list = []
    else:
        raw_entries, expanded_boxes = guard_data
        raw_boxes = [raw for raw, _is_face, _expanded in raw_entries]

    kept_chrome = chrome_4
    if any(chrome_4) and raw_entries:
        g_chrome = _guard_chrome_and_colour(chrome_4, raw_entries, width, height)
        min_rows = max(MIN_BORDER_PIXELS, int(height * CHROME_MIN_FRACTION))
        min_cols = max(MIN_BORDER_PIXELS, int(width * CHROME_MIN_FRACTION))
        mins = (min_rows, min_rows, min_cols, min_cols)
        kept_chrome = tuple(
            val if (val == orig or val >= least) else 0
            for val, orig, least in zip(g_chrome, chrome_4, mins)
        )
        if kept_chrome != chrome_4:
            levels, details = measure_inside(kept_chrome)
            if guard_data is None:
                ct, cb, cl, cr = kept_chrome
                l_in = luma_full[ct : height - cb, cl : width - cr]
                r_in = None if see_through else rgb_full[ct : height - cb, cl : width - cr]
                sp = (speck and not ct, speck and not cb)
                levels, details = _level_bars(
                    l_in, speck=sp, loose_allowed=False, rgb=r_in,
                    interface=(bool(ct), bool(cb)), return_details=True,
                )

    strict_black = details["strict_black"] or (0, 0, 0, 0)
    proven_extra = details.get("compound_proven") or details["flat_colour"] or (0, 0, 0, 0)
    blurred_extra = details.get("blurred") or (0, 0, 0, 0)
    k_top, k_bottom, k_left, k_right = kept_chrome
    # Only untouched chrome edges (where raw faces did not intersect chrome) and
    # pure outer strict black bars belong in strict_floor; flat colour, compound,
    # and 8-strip-aligned blurred frames stay subject to raw-box guard without
    # pulling back valid frames when faces sit cleanly inside the framed photo.
    proven_chrome = tuple(
        kept_chrome[i] if kept_chrome[i] == chrome_4[i] else 0
        for i in range(4)
    )
    strict_floor = tuple(proven_chrome[i] + strict_black[i] for i in range(4))
    base_cut = (
        k_top + proven_extra[0],
        k_bottom + proven_extra[1],
        k_left + proven_extra[2],
        k_right + proven_extra[3],
    )
    guarded_base = (
        _guard_chrome_and_colour(base_cut, raw_entries, width, height)
        if raw_entries
        else base_cut
    )
    # The floor exemption tests RAW boxes: expansion padding reaching into a
    # bar (hair headroom over a face framed inside the picture) must not by
    # itself block a proven cut; only a subject actually in the cut zone does.
    floor = _conditional_floor(guarded_base, strict_floor, raw_boxes, width, height)
    if any(blurred_extra):
        blur_cut = (
            k_top + max(proven_extra[0], blurred_extra[0]),
            k_bottom + max(proven_extra[1], blurred_extra[1]),
            k_left + max(proven_extra[2], blurred_extra[2]),
            k_right + max(proven_extra[3], blurred_extra[3]),
        )
        guarded_blur = (
            _guard_chrome_and_colour(blur_cut, raw_entries, width, height)
            if raw_entries
            else blur_cut
        )
        blur_floor = _conditional_floor(guarded_blur, floor, raw_boxes, width, height)
    else:
        blur_floor = floor

    def finish(level_name: str, bars) -> CropBox | None:
        bars = bars or (0, 0, 0, 0)
        total_cut = (
            k_top + bars[0],
            k_bottom + bars[1],
            k_left + bars[2],
            k_right + bars[3],
        )
        if not any(total_cut):
            return None
        human_guarded = False
        subject_tightened = False
        if expanded_boxes:
            guarded_full = _guarded_bars(total_cut, expanded_boxes, width, height)
            active_floor = floor if level_name == "conservative" else blur_floor
            final_cut = _conditional_floor(
                guarded_full, active_floor, raw_boxes, width, height
            )
            human_guarded = final_cut != total_cut
            final_cut, subject_tightened = _tighten_cut(
                final_cut, expanded_boxes, width, height, level_name
            )
        else:
            final_cut = total_cut
        top, bottom, left, right = final_cut
        if not (top or bottom or left or right):
            return None
        if height - top - bottom < height * MIN_CONTENT_FRACTION:
            return None
        if width - left - right < width * MIN_CONTENT_FRACTION:
            return None
        edges = tuple(
            name
            for name, rows_c, kept_c in (
                ("top", k_top, top),
                ("bottom", k_bottom, bottom),
                ("left", k_left, left),
                ("right", k_right, right),
            )
            if rows_c and kept_c >= rows_c
        )
        prov = _build_provenance(
            has_chrome=bool(edges),
            strict_black=details["strict_black"],
            flat_colour=details["flat_colour"],
            loose_colour=details["loose_colour"] if level_name == "aggressive" else None,
            gradient=details["gradient"] if level_name != "conservative" else None,
            bars=bars,
            human_guarded=human_guarded,
            subject_tightened=subject_tightened,
            has_black_bar=bool(details.get("has_black_bar", False)),
            blurred=details.get("blurred") if level_name != "conservative" else None,
        )
        box = CropBox(
            left=left,
            top=top,
            right=width - right,
            bottom=height - bottom,
            width=width,
            height=height,
            chrome=edges,
            provenance=prov,
        )
        return box if box.is_valid() else None

    return _order_level_boxes({name: finish(name, levels[name]) for name in CROP_LEVELS})


def _box_for(upright, *, chrome: tuple[int, ...] = (0, 0), speck: bool = False) -> CropBox | None:
    """The balanced box of :func:`_boxes_for`."""
    return _boxes_for(upright, chrome=chrome, speck=speck)["balanced"]


def detect_crop_levels(
    path: str | Path,
    *,
    cancelled: Callable[[], bool] | None = None,
    _dims_out: list[tuple[int, int]] | None = None,
) -> dict[str, CropBox | None]:
    """Suggest the crop for ``path`` at every aggressiveness level.

    Black bars, plus interface bars on screenshots. Uses JPEG DCT drafting for
    fast screening (including 1/2-scale pre-screening on large landscape
    shape-only JPEGs), avoids redundant full-buffer copies, and reuses the
    already-decoded full-resolution image for non-drafted formats (PNG/WebP/HEIC).
    """
    import numpy as np
    from PIL import Image, ImageOps

    if cancelled and cancelled():
        raise InterruptedError("scan cancelled")
    _register_heif()
    need_full_reopen = False
    with Image.open(path) as source:
        if getattr(source, "is_animated", False) or getattr(source, "n_frames", 1) > 1:
            return {name: None for name in CROP_LEVELS}
        raw_size = source.size
        src_format = source.format
        exif = _read_exif_fast(source)
        orient = exif.get(0x0112, 1) if exif else 1
        full_oriented_size = (raw_size[1], raw_size[0]) if orient in (5, 6, 7, 8) else raw_size
        evidence = screenshot_evidence(path, source, _exif=exif)
        is_jpeg = src_format in ("JPEG", "MPO")
        # Large landscape/desktop JPEGs matched only by 16:9/desktop aspect
        # ("shape") can safely pre-screen at 1/2 DCT (~1600px) and reopen at
        # full resolution whenever chrome or a candidate edge appears.
        shape_draft = (
            evidence == "shape"
            and is_jpeg
            and max(full_oriented_size) >= 2000
            and full_oriented_size[0] >= full_oriented_size[1]
        )
        if evidence is None and max(raw_size) > SCREEN_MAX_SIDE:
            s_d = SCREEN_MAX_SIDE / max(raw_size)
            source.draft("RGB", (max(8, round(raw_size[0] * s_d)), max(8, round(raw_size[1] * s_d))))
        elif shape_draft:
            s_d = 1600 / max(raw_size)
            source.draft("RGB", (max(8, round(raw_size[0] * s_d)), max(8, round(raw_size[1] * s_d))))
        draft_shrunk = source.size != raw_size
        if orient in (2, 3, 4, 5, 6, 7, 8):
            decoded = ImageOps.exif_transpose(source)
            decoded.load()
        else:
            source.load()
            decoded = source
        if _dims_out is not None:
            w, h = full_oriented_size if is_jpeg else decoded.size
            if w > 0 and h > 0:
                _dims_out.append((int(w), int(h)))

        if cancelled and cancelled():
            raise InterruptedError("scan cancelled")

        speck = evidence is not None  # a phone's privacy dot sits in a screenshot's bar
        # Keep the full-res decoded image alive for non-drafted formats (PNG/WebP/HEIC)
        # so a screening hit never pays for a second full-resolution decode.
        full_in_memory = not draft_shrunk
        if evidence is None and max(decoded.size) > SCREEN_MAX_SIDE:
            scale = SCREEN_MAX_SIDE / max(decoded.size)
            screened = decoded.resize(
                (max(8, round(decoded.size[0] * scale)), max(8, round(decoded.size[1] * scale))),
                Image.Resampling.BOX,
            )
        else:
            screened = decoded
        reduced = screened.size != full_oriented_size

        if evidence is not None:
            chrome = detect_screenshot_chrome(screened, certain=evidence != "shape")
            if any(chrome):
                if not reduced:
                    return _boxes_for(screened, chrome=chrome, speck=True, evidence=evidence)
                # Drafted shape-only JPEG showed chrome: reopen at full resolution below.
                need_full_reopen = True
            elif not reduced:
                return _boxes_for(screened, speck=speck, evidence=evidence)
        elif not reduced:
            return _boxes_for(screened, speck=speck, evidence=evidence)

        if not need_full_reopen:
            see_through = _see_through(screened)
            if see_through and _transparent_window_bars(screened, evidence=evidence) is not None:
                if full_in_memory:
                    return _boxes_for(decoded, speck=speck, evidence=evidence)
                need_full_reopen = True
            else:
                if see_through:
                    luma_s = _luma(screened)
                    rgb_s = None
                    if not _has_candidate_edge(luma_s):
                        return {name: None for name in CROP_LEVELS}
                else:
                    rgb_s = np.asarray(_flattened(screened))
                    if not _has_candidate_edge(rgb_s):
                        return {name: None for name in CROP_LEVELS}
                    luma_s = _rgb_to_luma(rgb_s)
                screen = _level_bars(
                    luma_s,
                    speck=speck,
                    loose_allowed=True,
                    rgb=rgb_s,
                )
                if screen["aggressive"] is None:
                    return {name: None for name in CROP_LEVELS}
                if full_in_memory:
                    if cancelled and cancelled():
                        raise InterruptedError("scan cancelled")
                    return _boxes_for(decoded, speck=speck, evidence=evidence)
                need_full_reopen = True

    if not need_full_reopen:
        return {name: None for name in CROP_LEVELS}
    if cancelled and cancelled():
        raise InterruptedError("scan cancelled")
    # The drafted JPEG quick pass found chrome or bars; measure accurately at full resolution.
    with Image.open(path) as full_source:
        if orient in (2, 3, 4, 5, 6, 7, 8):
            upright = ImageOps.exif_transpose(full_source)
            upright.load()
        else:
            full_source.load()
            upright = full_source
        if evidence is not None:
            chrome = detect_screenshot_chrome(upright, certain=evidence != "shape")
            if any(chrome):
                return _boxes_for(upright, chrome=chrome, speck=True, evidence=evidence)
        return _boxes_for(upright, speck=speck, evidence=evidence)


_DEFAULT_DETECT_CROP_LEVELS = detect_crop_levels


def detect_black_borders(path: str | Path) -> CropBox | None:
    """Suggest the crop for ``path``: black bars, plus interface bars on screenshots."""
    return detect_crop_levels(path)["balanced"]


def _ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _probe_video_stream(
    path: str | Path,
    *,
    cancelled: Callable[[], bool] | None = None,
) -> dict | None:
    """The first video stream's facts, in display orientation.

    ``width``/``height`` are the displayed size: a quarter-turn in the
    stream's rotation side data (or a legacy ``rotate`` tag) swaps the coded
    dimensions, matching what ffmpeg's auto-rotation produces on decode —
    the video counterpart of an image's EXIF transpose. Also reports color
    signaling tags so HDR / wide-gamut streams keep their transfer metadata.
    """
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-analyzeduration",
        "2000000",
        "-probesize",
        "5000000",
        "-select_streams",
        "v:0",
        "-show_entries",
        (
            "format=duration:stream=duration,width,height,codec_name,pix_fmt,"
            "color_primaries,color_transfer,color_space,color_range"
            ":stream_tags=rotate:stream_side_data=rotation"
        ),
        "-of",
        "json",
        "-i",
        str(path),
    ]
    try:
        rc, out, _err = _run_cancellable_command(cmd, cancelled=cancelled, timeout=60.0)
        if rc != 0:
            return None
        text = out.decode("utf-8", errors="replace") if isinstance(out, bytes) else (out or "")
        data = json.loads(text or "{}")
    except InterruptedError:
        raise
    except Exception:
        return None
    streams = data.get("streams") or []
    if not streams:
        return None
    stream = streams[0]
    try:
        width, height = int(stream["width"]), int(stream["height"])
    except (KeyError, TypeError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None
    duration = None
    for raw in (stream.get("duration"), (data.get("format") or {}).get("duration")):
        try:
            candidate = float(raw)
        except (TypeError, ValueError):
            continue
        if candidate > 0:
            duration = candidate
            break
    rotation = 0
    for side in stream.get("side_data_list") or []:
        if isinstance(side, dict) and side.get("rotation") is not None:
            try:
                rotation = round(float(side["rotation"]))
            except (TypeError, ValueError):
                pass
    if not rotation:
        try:
            rotation = round(float((stream.get("tags") or {}).get("rotate", 0)))
        except (TypeError, ValueError):
            rotation = 0
    if rotation % 360 in (90, 270):
        width, height = height, width
    return {
        "duration": duration,
        "width": width,
        "height": height,
        "codec_name": stream.get("codec_name") or "",
        "pix_fmt": stream.get("pix_fmt") or "",
        "color_primaries": stream.get("color_primaries") or "",
        "color_trc": stream.get("color_transfer") or "",
        "color_space": stream.get("color_space") or "",
        "color_range": stream.get("color_range") or "",
    }



_ORIGINAL_PROBE_VIDEO_STREAM = _probe_video_stream

def _video_frame_luma(path: str | Path, timestamp: float):
    """One frame's luma at native (display) size, or ``None`` when unreadable.

    Decoding honours the stream's rotation, as every player does, so the
    frame is upright and bars are measured where the viewer sees them.
    """
    from io import BytesIO

    from PIL import Image

    from .similar_video import _hwaccel_args

    hwaccel = _hwaccel_args()
    for accel in (hwaccel, ()) if hwaccel else ((),):
        command = [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            *accel, "-ss", f"{timestamp:.6f}", "-threads", "1",
            "-i", str(path), "-an", "-sn", "-frames:v", "1",
            "-c:v", "ppm", "-f", "image2pipe", "pipe:1",
        ]
        try:
            result = subprocess.run(command, capture_output=True, timeout=60, check=False)
        except Exception:
            return None
        if result.returncode == 0 and result.stdout.startswith(b"P6"):
            try:
                with Image.open(BytesIO(result.stdout)) as frame:
                    return _luma(frame)
            except Exception:
                return None
    return None


def _video_frame_rgb(path: str | Path, timestamp: float):
    """One frame as a guard-sized RGB array (boxes are fractions, so the
    downscale loses nothing the guard needs)."""
    from io import BytesIO

    import numpy as np
    from PIL import Image

    from .similar_video import _hwaccel_args

    hwaccel = _hwaccel_args()
    for accel in (hwaccel, ()) if hwaccel else ((),):
        command = [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            *accel, "-ss", f"{timestamp:.6f}", "-threads", "1",
            "-i", str(path), "-an", "-sn", "-frames:v", "1",
            "-vf", f"scale='min({GUARD_MAX_SIDE},iw)':-2",
            "-c:v", "ppm", "-f", "image2pipe", "pipe:1",
        ]
        try:
            result = subprocess.run(command, capture_output=True, timeout=60, check=False)
        except Exception:
            return None
        if result.returncode == 0 and result.stdout.startswith(b"P6"):
            try:
                with Image.open(BytesIO(result.stdout)) as frame:
                    return np.asarray(frame.convert("RGB"))
            except Exception:
                return None
    return None


_DEFAULT_VIDEO_FRAME_LUMA = _video_frame_luma
_DEFAULT_VIDEO_FRAME_RGB = _video_frame_rgb


def _parse_ppm_frames(blob: bytes) -> list:
    """Parse concatenated binary ``P6`` PPM images into uint8 RGB arrays."""
    import numpy as np

    frames: list = []
    pos = 0
    total = len(blob)
    ws = b" \t\r\n"
    while pos < total:
        while pos < total and blob[pos : pos + 1] in ws:
            pos += 1
        if pos >= total or blob[pos : pos + 2] != b"P6":
            break
        pos += 2
        tokens: list[int] = []
        while len(tokens) < 3 and pos < total:
            while pos < total and blob[pos : pos + 1] in ws:
                pos += 1
            if pos < total and blob[pos : pos + 1] == b"#":
                nl = blob.find(b"\n", pos)
                pos = total if nl == -1 else nl + 1
                continue
            start = pos
            while pos < total and blob[pos : pos + 1] not in ws and blob[pos : pos + 1] != b"#":
                pos += 1
            if pos == start:
                break
            tokens.append(int(blob[start:pos]))
        if len(tokens) != 3 or pos >= total:
            break
        w, h, maxval = tokens
        if w <= 0 or h <= 0 or maxval != 255:
            break
        pos += 1  # single whitespace byte before raster data
        need = w * h * 3
        if pos + need > total:
            break
        arr = np.frombuffer(blob, dtype=np.uint8, count=need, offset=pos).reshape((h, w, 3)).copy()
        frames.append(arr)
        pos += need
    return frames


def _run_cancellable_command(
    command: list[str],
    *,
    cancelled: Callable[[], bool] | None = None,
    timeout: float = 60.0,
) -> tuple[int, bytes, bytes]:
    """Run ``command`` capturing stdout/stderr while honoring cooperative ``cancelled``."""
    import time

    if cancelled and cancelled():
        raise InterruptedError("scan cancelled")
    if cancelled is None:
        result = subprocess.run(command, capture_output=True, timeout=timeout, check=False)
        return result.returncode, result.stdout, result.stderr
    proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []

    def drain(stream, bucket):
        assert stream is not None
        bucket.append(stream.read())

    t_out = threading.Thread(target=drain, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=drain, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()
    deadline = time.monotonic() + timeout
    while proc.poll() is None:
        if cancelled():
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
            t_out.join(timeout=1)
            t_err.join(timeout=1)
            raise InterruptedError("scan cancelled")
        if time.monotonic() > deadline:
            proc.kill()
            proc.wait(timeout=2)
            t_out.join(timeout=1)
            t_err.join(timeout=1)
            raise subprocess.TimeoutExpired(command, timeout)
        time.sleep(0.02)
    t_out.join(timeout=5)
    t_err.join(timeout=5)
    return proc.returncode, b"".join(out_chunks), b"".join(err_chunks)



_ORIGINAL_RUN_CANCELLABLE_COMMAND = _run_cancellable_command
_ORIGINAL_SUBPROCESS_RUN = subprocess.run

def _replace_fps_mode_legacy(command: list[str]) -> list[str]:
    """Replace ``-fps_mode passthrough`` with ``-vsync passthrough`` for older ffmpeg."""
    legacy = list(command)
    for idx in range(len(legacy) - 1):
        if legacy[idx] == "-fps_mode":
            legacy[idx] = "-vsync"
    return legacy


def _single_screened_rgb_frame(
    path: str | Path,
    timestamp: float,
    sw: int,
    sh: int,
    *,
    cancelled: Callable[[], bool] | None = None,
):
    from .similar_video import _hwaccel_args

    hwaccel = _hwaccel_args()
    for accel in (hwaccel, ()) if hwaccel else ((),):
        cmd = [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            *accel, "-ss", f"{timestamp:.6f}", "-threads", "1",
            "-i", str(path), "-an", "-sn", "-frames:v", "1",
            "-vf", f"scale={sw}:{sh}:flags=area,setsar=1,format=rgb24",
            "-c:v", "ppm", "-f", "image2pipe", "pipe:1",
        ]
        try:
            rc, out, _err = _run_cancellable_command(cmd, cancelled=cancelled)
        except InterruptedError:
            raise
        except Exception:
            return None
        if rc == 0 and out.startswith(b"P6"):
            parsed = _parse_ppm_frames(out)
            if parsed and parsed[0].shape[:2] == (sh, sw):
                return parsed[0]
    return None


def _decode_video_sample_frames(
    path: str | Path,
    timestamps: list[float],
    width: int,
    height: int,
    *,
    cancelled: Callable[[], bool] | None = None,
    native_out: list | None = None,
    max_side: int | None = SCREEN_MAX_SIDE,
) -> list:
    """Decode all sampled frames at screened RGB size in one pass.

    When ``native_out`` is a list and OpenCV decodes frames whose native size
    exceeds the screened size (up to 1080p), the native-resolution RGB frames
    are appended so candidate bars can refine to exact native pixels without a
    second decode.
    """
    from .similar_video import _hwaccel_args

    longest = max(width, height)
    if max_side is not None and longest > max_side:
        scale_f = max_side / longest
        sw = max(8, round(width * scale_f))
        sh = max(8, round(height * scale_f))
    else:
        sw, sh = width, height

    keep_native = (
        native_out is not None
        and (sw, sh) != (width, height)
        and width * height <= 1920 * 1080
    )

    if (
        _run_cancellable_command is _ORIGINAL_RUN_CANCELLABLE_COMMAND
        and subprocess.run is _ORIGINAL_SUBPROCESS_RUN
        and timestamps
    ):
        from .image_detail import _get_cv2

        cv2 = _get_cv2()
        if cv2 is not None and Path(path).is_file():
            cap = None
            try:
                cap = cv2.VideoCapture(str(path))
                if cap.isOpened():
                    fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
                    fc = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
                    cap_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
                    cap_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
                    if fps > 0.1 and fc >= 1 and (cap_w, cap_h) == (width, height):
                        def _to_rgb_pair(bgr):
                            if keep_native:
                                native_rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
                                small = cv2.resize(native_rgb, (sw, sh), interpolation=cv2.INTER_AREA)
                                return small, native_rgb
                            if (bgr.shape[1], bgr.shape[0]) != (sw, sh):
                                bgr = cv2.resize(bgr, (sw, sh), interpolation=cv2.INTER_AREA)
                            return cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB), None

                        targets = [min(max(0, math.ceil(t * fps - 1e-6)), fc - 1) for t in timestamps]
                        max_t = max(targets)
                        # Single-pass sequential grab beats repeated H.264 seeks
                        # for short clips even at 1080p/4K and avoids seeking past
                        # the final frame's PTS on low-fps videos.
                        if fc <= 600 and max_t <= 600 and (
                            (width * height <= 1280 * 720)
                            or (max_t * width * height <= 260_000_000)
                        ):
                            tset = set(targets)
                            grabbed = {}
                            grabbed_nat = {}
                            idx = 0
                            while idx <= max_t:
                                if cancelled and (idx & 31) == 0 and cancelled():
                                    raise InterruptedError("scan cancelled")
                                if not cap.grab():
                                    break
                                if idx in tset:
                                    ok, bgr = cap.retrieve()
                                    if not ok or bgr is None:
                                        grabbed = {}
                                        break
                                    sm, nat = _to_rgb_pair(bgr)
                                    grabbed[idx] = sm
                                    if keep_native:
                                        grabbed_nat[idx] = nat
                                idx += 1
                            if len(grabbed) == len(tset):
                                if keep_native:
                                    native_out.extend(grabbed_nat[t] for t in targets)
                                return [grabbed[t] for t in targets]
                        else:
                            out_frames = []
                            out_native = []
                            for t in timestamps:
                                if cancelled and cancelled():
                                    raise InterruptedError("scan cancelled")
                                cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000.0)
                                ok, bgr = cap.read()
                                if (not ok or bgr is None) and fc >= 1:
                                    # Low-fps clips can have their last PTS slightly
                                    # before 0.92 * duration; clamp to the last frame.
                                    cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, fc - 1))
                                    ok, bgr = cap.read()
                                if not ok or bgr is None:
                                    out_frames = []
                                    break
                                sm, nat = _to_rgb_pair(bgr)
                                out_frames.append(sm)
                                if keep_native:
                                    out_native.append(nat)
                            if len(out_frames) == len(timestamps):
                                if keep_native:
                                    native_out.extend(out_native)
                                return out_frames
            except InterruptedError:
                raise
            except Exception:
                pass
            finally:
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:
                        pass

    hwaccel = _hwaccel_args()
    n = len(timestamps)
    filter_parts = [
        f"[{i}:v]trim=end_frame=1,scale={sw}:{sh}:flags=area,setsar=1,format=rgb24,setpts=N/TB[v{i}]"
        for i in range(n)
    ]
    filter_parts.append("".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[out]")
    filter_graph = ";".join(filter_parts)

    for accel in (hwaccel, ()) if hwaccel else ((),):
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error"]
        for t in timestamps:
            cmd.extend([*accel, "-ss", f"{t:.6f}", "-threads", "1", "-i", str(path)])
        cmd.extend([
            "-filter_complex", filter_graph,
            "-map", "[out]", "-fps_mode", "passthrough",
            "-an", "-sn", "-c:v", "ppm", "-f", "image2pipe", "pipe:1",
        ])
        try:
            rc, out, err = _run_cancellable_command(cmd, cancelled=cancelled)
            if rc != 0 and b"fps_mode" in err.lower():
                rc, out, err = _run_cancellable_command(
                    _replace_fps_mode_legacy(cmd), cancelled=cancelled
                )
        except InterruptedError:
            raise
        except Exception:
            break
        if rc == 0 and out.startswith(b"P6"):
            frames = _parse_ppm_frames(out)
            if len(frames) == n and all(f.shape[:2] == (sh, sw) for f in frames):
                return frames
    return [
        _single_screened_rgb_frame(path, t, sw, sh, cancelled=cancelled)
        for t in timestamps
    ]


def _majority_bars(per_frame) -> tuple[int, int, int, int] | None:
    """Bars the majority of pictured frames carry, at their median thickness.

    ``per_frame`` holds one bar tuple (or ``None`` for a black/unreadable
    frame) per sampled position. Mixed clips — boxed main content with a
    full-frame intro or tail — only accept a crop when strictly more than
    ``VIDEO_MAJORITY`` (70%) of pictured frames share it, so substantial
    full-frame sections (e.g. 40%) are never permanently cropped. Fewer
    than ``VIDEO_MIN_USABLE_FRAMES`` pictured frames prove nothing.
    """
    import numpy as np

    pictured = [bars for bars in per_frame if bars is not None]
    if len(pictured) < VIDEO_MIN_USABLE_FRAMES:
        return None
    edges = []
    for edge in range(4):
        positives = [bars[edge] for bars in pictured if bars[edge] > 0]
        if len(positives) > len(pictured) * VIDEO_MAJORITY:
            edges.append(int(np.median(positives)))
        else:
            edges.append(0)
    return tuple(edges) if any(edges) else None


def _black_frame(luma) -> bool:
    import numpy as np

    return luma is None or (
        float(np.mean(luma > DARK_LUMA + BAR_TOLERANCE)) < VIDEO_BLACK_FRAME_FRACTION
    )


def _blurred_seam_axis(lumas, *, axis: int, precomputed_laps=None) -> tuple[int, int] | None:
    """Detect stationary bilateral blurred/mirrored bars along one axis.

    ``axis=1`` checks left/right pillarbox seams; ``axis=0`` checks top/bottom
    letterbox seams. Requires crisp central content, low outer high-frequency
    Laplacian energy on BOTH sides with non-flat macro colour variation (distinct
    from empty solid walls/sky), a sharp straight step aligned across horizontal/
    vertical strips, and stationarity across sampled frames.
    """
    import numpy as np

    ref_shape = lumas[0].shape
    h, w = ref_shape
    dim = w if axis == 1 else h
    cross = h if axis == 1 else w
    min_bar = max(16, int(dim * 0.08))
    max_bar = int(dim * 0.42)
    if min_bar >= max_bar or dim < 64 or cross < 48:
        return None

    laps = []
    if precomputed_laps is not None:
        for base_lap in precomputed_laps:
            lap = base_lap if axis == 1 else base_lap.T
            prof = np.zeros(dim, dtype=np.float32)
            prof[1:-1] = lap.mean(axis=0)
            prof[0] = prof[1]
            prof[-1] = prof[-2]
            laps.append((lap, prof))
    else:
        for frame in lumas:
            g = frame.astype(np.int16)
            if axis == 0:
                g = g.T
            c = g[1:-1, 1:-1]
            lap = np.abs(4 * c - g[:-2, 1:-1] - g[2:, 1:-1] - g[1:-1, :-2] - g[1:-1, 2:])
            prof = np.zeros(dim, dtype=np.float32)
            prof[1:-1] = lap.mean(axis=0)
            prof[0] = prof[1]
            prof[-1] = prof[-2]
            laps.append((lap, prof))

    med_prof = np.median(np.stack([p for _, p in laps], axis=0), axis=0)
    c0, c1 = int(dim * 0.35), int(dim * 0.65)
    # Use max(median, mean) so sharp frames with smooth interior patches
    # (skin, graphic panels, colour bars) still register as crisp content.
    e_center = max(float(np.median(med_prof[c0:c1])), float(np.mean(med_prof[c0:c1])))
    if e_center < 4.0:
        return None
    outer_pad = max(4, min(12, min_bar // 4))
    outer_floor = max(
        float(np.percentile(med_prof[outer_pad:min_bar], 95)),
        float(np.percentile(med_prof[dim - min_bar : dim - outer_pad], 95)),
    )
    blur_thresh = min(4.6, max(2.8, outer_floor * 1.45, e_center * 0.30))

    def scan_inward(profile) -> int | None:
        idx = 3
        strong_seam = max(10.0, blur_thresh * 3.0)
        while idx < max_bar:
            if profile[idx] > blur_thresh:
                if profile[idx] >= strong_seam:
                    return idx
                # Require sustained interior detail (not an isolated mild blur ripple
                # that immediately drops back to smooth blur).
                win = profile[idx : min(dim - 3, idx + 12)]
                run = int(np.sum(profile[idx : min(max_bar + 4, idx + 4)] > blur_thresh))
                if run >= 3 and float(np.mean(win)) >= blur_thresh * 1.15:
                    return idx
            idx += 1
        return None

    left = scan_inward(med_prof)
    right = scan_inward(med_prof[::-1])
    if left is None or right is None:
        return None
    if left < min_bar or right < min_bar:
        return None
    if dim - left - right < dim * MIN_CONTENT_FRACTION:
        return None
    if abs(left - right) > max(24, int(dim * 0.12)):
        return None

    # Snap precisely to the outermost strong seam step within ±4px of the
    # threshold crossing so high-contrast interior edges never pull the crop inward.
    def refine_seam(est: int, from_left: bool) -> int:
        pos = est if from_left else (dim - est)
        lo = max(3, pos - 4)
        hi = min(dim - 4, pos + 4)
        if lo >= hi:
            return est
        per_frame = []
        for frame in lumas:
            sl = frame[:, lo : hi + 1] if axis == 1 else frame[lo : hi + 1, :].T
            g_win = sl.astype(np.int16)
            per_frame.append(np.median(np.abs(g_win[:, 1:] - g_win[:, :-1]), axis=0))
        window = np.median(np.stack(per_frame, axis=0), axis=0)
        peak = float(window.max())
        if peak >= 5.0:
            thresh = max(5.0, 0.55 * peak)
            idxs = np.flatnonzero(window >= thresh)
            chosen = int(idxs[0]) if from_left else int(idxs[-1])
            col = lo + chosen + 1
            return col if from_left else (dim - col)
        return est

    left = refine_seam(left, True)
    right = refine_seam(right, False)
    if left < min_bar or right < min_bar or dim - left - right < dim * MIN_CONTENT_FRACTION:
        return None

    # Verify outer blurred mean Laplacian, sharp inner/outer energy contrast, and macro std.
    margin = max(4, min(12, min_bar // 4))
    inner_zone = med_prof[left + 2 : dim - right - 2]
    if not len(inner_zone):
        return None
    e_in_mean = float(np.mean(inner_zone))
    e_out_l = float(np.mean(med_prof[margin : max(margin + 1, left - 3)]))
    e_out_r = float(np.mean(med_prof[dim - right + 3 : max(dim - right + 4, dim - margin)]))
    if e_out_l > 3.5 or e_out_r > 3.5:
        return None
    if e_in_mean / max(e_out_l, 0.35) < 3.5 or e_in_mean / max(e_out_r, 0.35) < 3.5:
        return None

    # Distinguish blurred footage from solid walls/clear sky across all pictured
    # frames: heavily blurred H.264 outer bands (e.g. sigma=25) can drop to std
    # ~1.2-2.5 while still carrying smooth macro gradient/range (>=4.0 p95-p5).
    outer_l = [f[:, : left - 3] if axis == 1 else f[: left - 3, :] for f in lumas]
    outer_r = [f[:, dim - right + 3 :] if axis == 1 else f[dim - right + 3 :, :] for f in lumas]
    max_std = max(
        max(float(np.std(arr)) for arr in outer_l),
        max(float(np.std(arr)) for arr in outer_r),
    )
    if max_std < 1.2:
        p_ranges = [
            float(np.percentile(arr, 95) - np.percentile(arr, 5))
            for arr in (outer_l[0], outer_r[0])
        ]
        if max(p_ranges) < 4.0:
            return None

    # Strip-alignment check: at least 3 of 4 orthogonal strips transition cleanly near seam.
    lap_med = np.median(np.stack([lp for lp, _ in laps], axis=0), axis=0)
    sh_lap = lap_med.shape[0]
    strip_tol = max(6, int(dim * 0.02))
    l_strips: list[int] = []
    r_strips: list[int] = []
    for q in range(4):
        r0 = int(sh_lap * (0.1 + 0.2 * q))
        r1 = int(sh_lap * (0.3 + 0.2 * q))
        if r1 <= r0:
            continue
        sp = np.zeros(dim, dtype=np.float32)
        sp[1:-1] = lap_med[r0:r1].mean(axis=0)
        sl = scan_inward(sp)
        sr = scan_inward(sp[::-1])
        if sl is not None and abs(sl - left) <= strip_tol:
            l_strips.append(sl)
        if sr is not None and abs(sr - right) <= strip_tol:
            r_strips.append(sr)
    if len(l_strips) < 3 or len(r_strips) < 3:
        return None

    # Per-frame stationarity across at least VIDEO_MAJORITY of pictured frames.
    good_frames = 0
    for _, prof in laps:
        fl = scan_inward(prof)
        fr = scan_inward(prof[::-1])
        if fl is not None and fr is not None and abs(fl - left) <= strip_tol and abs(fr - right) <= strip_tol:
            good_frames += 1
    if good_frames <= len(lumas) * VIDEO_MAJORITY:
        return None
    return (left, right)


def _detect_blurred_video_bars(lumas) -> tuple[int, int, int, int] | None:
    """Detect stationary bilateral blurred/mirrored pillarbox or letterbox video bars."""
    import numpy as np

    pictured = [frame for frame in lumas if not _black_frame(frame)]
    if len(pictured) < VIDEO_MIN_USABLE_FRAMES:
        return None
    shapes = {frame.shape for frame in pictured}
    if len(shapes) != 1:
        return None
    h, w = pictured[0].shape
    if h < 48 or w < 48:
        return None
    # The 5-point Laplacian is symmetric under transpose; compute it once per frame.
    base_laps = []
    for frame in pictured:
        g = frame.astype(np.int16)
        c = g[1:-1, 1:-1]
        base_laps.append(
            np.abs(4 * c - g[:-2, 1:-1] - g[2:, 1:-1] - g[1:-1, :-2] - g[1:-1, 2:])
        )
    lr = _blurred_seam_axis(pictured, axis=1, precomputed_laps=base_laps)
    if lr is not None:
        return (0, 0, lr[0], lr[1])
    tb = _blurred_seam_axis(pictured, axis=0, precomputed_laps=base_laps)
    if tb is not None:
        return (tb[0], tb[1], 0, 0)
    return None


def _refine_blurred_seam_native(
    nat_lumas,
    est_bars: tuple[int, int, int, int],
    scale_x: float,
    scale_y: float,
    *,
    rgbs=None,
) -> tuple[int, int, int, int]:
    """Snap a downscaled blurred-bar seam to exact native pixels in a narrow strip."""
    import numpy as np

    usable = [f for f in nat_lumas if f is not None and not _black_frame(f)]
    if not usable:
        return est_bars
    h, w = usable[0].shape[:2]
    usable_rgb = (
        [
            r
            for r, f in zip(rgbs, nat_lumas)
            if r is not None and f is not None and not _black_frame(f) and r.shape[:2] == (h, w)
        ]
        if rgbs is not None
        else None
    )
    t, b, l, r = est_bars

    def refine_one(est: int, *, axis: int, from_start: bool) -> int:
        if est <= 0:
            return 0
        dim = w if axis == 1 else h
        scale = scale_x if axis == 1 else scale_y
        pad = max(10, math.ceil(scale * 5))
        pos = est if from_start else (dim - est)
        lo = max(4, pos - pad)
        hi = min(dim - 5, pos + pad)
        if hi - lo < 6:
            return est
        step_list = []
        lap_list = []
        # Include 1 extra pixel on each side for the 5-point Laplacian inside [lo, hi].
        for idx, frame in enumerate(usable):
            sl_l = frame[:, lo - 1 : hi + 2] if axis == 1 else frame[lo - 1 : hi + 2, :].T
            g = sl_l.astype(np.int16)
            lap = np.abs(4 * g[1:-1, 1:-1] - g[:-2, 1:-1] - g[2:, 1:-1] - g[1:-1, :-2] - g[1:-1, 2:])
            lap_list.append(lap.mean(axis=0))
            if usable_rgb is not None and idx < len(usable_rgb):
                sl_r = (
                    usable_rgb[idx][:, lo : hi + 1]
                    if axis == 1
                    else usable_rgb[idx][lo : hi + 1, :].transpose(1, 0, 2)
                ).astype(np.int16)
                diff = np.abs(sl_r[:, 1:] - sl_r[:, :-1]).max(axis=2)
            else:
                g_in = g[:, 1:-1]
                diff = np.abs(g_in[:, 1:] - g_in[:, :-1])
            step_list.append(np.median(diff, axis=0))
        step = np.median(np.stack(step_list, axis=0), axis=0)
        lap_prof = np.median(np.stack(lap_list, axis=0), axis=0)
        # Prefer the outermost sharp single-pixel boundary step where outer
        # side is still smooth blur.
        peak_step = float(step.max())
        if peak_step >= 5.0:
            thresh = max(4.5, 0.50 * peak_step)
            idxs = np.flatnonzero(step >= thresh)
            # Pick the outermost candidate whose outer neighbour is low-energy blur.
            order = idxs if from_start else idxs[::-1]
            outer_ref = float(np.median(lap_prof[:3] if from_start else lap_prof[-3:]))
            lap_cap = max(3.5, outer_ref * 3.0 + 1.5)
            for cand in order:
                c_i = int(cand)
                out_slice = lap_prof[max(0, c_i - 3) : c_i] if from_start else lap_prof[c_i + 2 : min(len(lap_prof), c_i + 5)]
                if out_slice.size == 0 or float(np.mean(out_slice)) <= lap_cap:
                    col = lo + c_i + 1
                    return col if from_start else (dim - col)
            chosen = int(order[0])
            col = lo + chosen + 1
            return col if from_start else (dim - col)
        # Fallback: first sharp Laplacian rise.
        peak_lap = float(lap_prof.max())
        if peak_lap >= 6.0:
            idxs = np.flatnonzero(lap_prof >= max(4.0, 0.40 * peak_lap))
            chosen = int(idxs[0]) if from_start else int(idxs[-1])
            col = lo + chosen
            return col if from_start else (dim - col)
        return est

    nt = refine_one(t, axis=0, from_start=True) if t else 0
    nb = refine_one(b, axis=0, from_start=False) if b else 0
    nl = refine_one(l, axis=1, from_start=True) if l else 0
    nr = refine_one(r, axis=1, from_start=False) if r else 0
    if h - nt - nb < h * MIN_CONTENT_FRACTION:
        nt, nb = t, b
    if w - nl - nr < w * MIN_CONTENT_FRACTION:
        nl, nr = l, r
    return (nt, nb, nl, nr)


def _refine_static_ui_native(
    native_rgbs,
    est_ui: tuple[int, int, int, int],
    scale_y: float,
) -> tuple[int, int, int, int]:
    """Snap a downscaled static-UI video bar to the exact native static->moving row."""
    import numpy as np

    usable = [f for f in native_rgbs if f is not None and isinstance(f, np.ndarray) and f.ndim == 3]
    if len(usable) < VIDEO_MIN_USABLE_FRAMES:
        return est_ui
    h = usable[0].shape[0]
    t, b, l, r = est_ui
    pad = max(8, math.ceil(scale_y * 4))

    def snap_edge(est: int, *, reverse: bool) -> int:
        if est <= 0:
            return 0
        lo = max(0, est - pad)
        hi = min(h, est + pad + 1)
        if hi - lo < 4:
            return est
        if reverse:
            slices = [f[h - hi : h - lo][::-1] for f in usable]
        else:
            slices = [f[lo:hi] for f in usable]
        stack = np.stack(slices, axis=0).astype(np.float32)
        row_static = (np.std(stack, axis=0).max(axis=2) <= 2.5).mean(axis=1)
        # Find the last row in the window that is still >=0.88 static followed
        # by moving video (<0.82 static).
        moving = np.flatnonzero(row_static < 0.82)
        if not moving.size:
            return est
        first_move = int(moving[0])
        if first_move == 0:
            return est
        if float(row_static[first_move - 1]) >= 0.84:
            return lo + first_move
        return est

    nt = snap_edge(t, reverse=False) if t else 0
    nb = snap_edge(b, reverse=True) if b else 0
    if h - nt - nb < h * MIN_CONTENT_FRACTION:
        return est_ui
    return (nt, nb, l, r)


def _detect_static_video_ui_bars(rgbs, lumas) -> tuple[int, int, int, int] | None:
    """Detect stationary screen-recording UI bars over a changing interior video.

    Requires temporal constancy (``std(frames, axis=0) <= 2.5`` along outer
    rows), real motion inside the kept picture (rejecting static clips), AND
    spatial interface structure from ``detect_screenshot_chrome`` so tripod sky/
    wall clips with static edges are never misclassified as screen recordings.
    """
    import numpy as np
    from PIL import Image

    usable_indices = [
        idx
        for idx, (rgb, luma) in enumerate(zip(rgbs, lumas))
        if rgb is not None
        and isinstance(rgb, np.ndarray)
        and rgb.ndim == 3
        and not _black_frame(luma)
        and rgb.shape[:2] == lumas[idx].shape[:2]
    ]
    if len(usable_indices) < VIDEO_MIN_USABLE_FRAMES:
        return None
    shapes = {rgbs[i].shape for i in usable_indices}
    if len(shapes) != 1:
        return None
    usable = [rgbs[i] for i in usable_indices]
    height = usable[0].shape[0]
    min_rows = max(MIN_BORDER_PIXELS, int(height * CHROME_MIN_FRACTION))
    # Quick outer-row check rejects ordinary non-screen-recording videos before
    # allocating a multi-frame float32 stack across the whole resolution.
    peek = min(height, max(4, min_rows))
    top_peek = np.std(np.stack([f[:peek] for f in usable], axis=0).astype(np.float32), axis=0).max(axis=2)
    bot_peek = np.std(np.stack([f[height - peek :] for f in usable], axis=0).astype(np.float32), axis=0).max(axis=2)
    if (
        float((top_peek <= 2.5).mean(axis=1)[:2].max()) < 0.78
        and float((bot_peek <= 2.5).mean(axis=1)[-2:].max()) < 0.78
    ):
        return None

    stack = np.stack(usable, axis=0).astype(np.float32)
    temp_std = np.std(stack, axis=0).max(axis=2)
    row_static = (temp_std <= 2.5).mean(axis=1)

    max_band = int(height * 0.40)

    def walk_static(rows) -> int:
        band = 0
        gaps = 0
        for row_frac in rows[:max_band]:
            if row_frac >= 0.90:
                band += 1
                gaps = 0
            elif gaps < 2 and row_frac >= 0.78:
                gaps += 1
                band += 1
            else:
                break
        return band - gaps

    static_top = walk_static(row_static)
    static_bottom = walk_static(row_static[::-1])
    if static_top < min_rows and static_bottom < min_rows:
        return None
    if static_top + static_bottom > height * 0.45:
        return None
    interior_std = temp_std[static_top : height - static_bottom]
    if interior_std.size == 0 or float((interior_std >= 4.0).mean()) < 0.15:
        return None

    med_rgb = np.median(stack, axis=0).astype(np.uint8)
    check_edges = tuple(
        edge
        for edge, active in (("top", static_top >= min_rows), ("bottom", static_bottom >= min_rows))
        if active
    )
    chrome = detect_screenshot_chrome(
        Image.fromarray(med_rgb), certain=True, edges=check_edges
    )
    c_top, c_bottom = chrome[0], chrome[1]
    keep_top = (
        min(c_top, static_top + 2)
        if static_top >= min_rows and c_top >= min_rows and c_top <= static_top + 6
        else 0
    )
    keep_bottom = (
        min(c_bottom, static_bottom + 2)
        if static_bottom >= min_rows and c_bottom >= min_rows and c_bottom <= static_bottom + 6
        else 0
    )
    if not (keep_top or keep_bottom):
        return None
    if height - keep_top - keep_bottom < height * MIN_CONTENT_FRACTION:
        return None
    return (keep_top, keep_bottom, 0, 0)


def _frame_bars(lumas, *, aggressive: bool):
    """Per-frame bar tuples; ``None`` where a frame is black or unreadable."""
    return [
        None if _black_frame(luma) else _combined_bars(luma, aggressive=aggressive) or (0, 0, 0, 0)
        for luma in lumas
    ]


def _frame_level_bars(lumas, *, loose_allowed: bool, rgbs=None, return_details: bool = False):
    """Per-level majority bars over pictured frames (with optional flat colour bars).

    Each level takes its own majority, then strict monotonic merging from
    conservative -> balanced -> aggressive so higher levels never cut less than
    lower levels even when medians form over slightly different frame subsets.
    """
    import numpy as np

    per_level: dict[str, list] = {name: [] for name in CROP_LEVELS}
    per_strict_black: list = []
    per_flat_colour: list = []
    per_loose_colour: list = []
    per_gradient: list = []
    any_inner_black = False
    # Gradient screening: the gradient scan is the most expensive per-frame
    # pass, and a gradient edge only matters when >70% of pictured frames
    # carry it. Screen the first two pictured frames; when no edge can
    # still reach that majority even if every remaining frame hits, the
    # remaining frames skip the scan (their gradient vote stays empty).
    pictured_total = sum(1 for frame_luma in lumas if not _black_frame(frame_luma))
    pictured_seen = 0
    gradient_screen_hits = [0, 0, 0, 0]
    gradient_screened = False
    skip_gradient = False
    for idx, luma in enumerate(lumas):
        if _black_frame(luma):
            for frames in per_level.values():
                frames.append(None)
            per_strict_black.append(None)
            per_flat_colour.append(None)
            per_loose_colour.append(None)
            per_gradient.append(None)
            continue
        rgb = None
        if loose_allowed and rgbs is not None:
            candidate = rgbs[idx]
            if (
                isinstance(candidate, np.ndarray)
                and candidate.ndim == 3
                and candidate.shape[:2] == luma.shape[:2]
            ):
                rgb = candidate
        levels, details = _level_bars(
            luma,
            loose_allowed=loose_allowed,
            rgb=rgb,
            return_details=True,
            allow_blurred=False,
            skip_gradient=skip_gradient,
        )
        pictured_seen += 1
        if not gradient_screened:
            found_gradient = details["gradient"] or (0, 0, 0, 0)
            for edge in range(4):
                if found_gradient[edge] > 0:
                    gradient_screen_hits[edge] += 1
            if pictured_seen >= 2:
                gradient_screened = True
                remaining = pictured_total - pictured_seen
                skip_gradient = not any(
                    hits + remaining > VIDEO_MAJORITY * pictured_total
                    for hits in gradient_screen_hits
                )
        for name in CROP_LEVELS:
            per_level[name].append(levels[name] or (0, 0, 0, 0))
        per_strict_black.append(details["strict_black"] or (0, 0, 0, 0))
        per_flat_colour.append(details["flat_colour"] or (0, 0, 0, 0))
        per_loose_colour.append(details["loose_colour"] or (0, 0, 0, 0))
        per_gradient.append(details["gradient"] or (0, 0, 0, 0))
        if details.get("has_black_bar"):
            any_inner_black = True
    bars: dict[str, tuple[int, int, int, int] | None] = {
        name: _majority_bars(per_level[name]) for name in CROP_LEVELS
    }
    if bars["conservative"] is not None:
        bars["balanced"] = (
            bars["conservative"]
            if bars["balanced"] is None
            else tuple(max(a, b) for a, b in zip(bars["balanced"], bars["conservative"]))
        )
    if bars["balanced"] is not None:
        bars["aggressive"] = (
            bars["balanced"]
            if bars["aggressive"] is None
            else tuple(max(a, b) for a, b in zip(bars["aggressive"], bars["balanced"]))
        )
    if return_details:
        maj_strict = _majority_bars(per_strict_black)
        return bars, {
            "strict_black": maj_strict,
            "per_frame_strict": per_strict_black,
            "has_black_bar": bool(maj_strict is not None or any_inner_black),
            "flat_colour": _majority_bars(per_flat_colour),
            "loose_colour": _majority_bars(per_loose_colour),
            "gradient": _majority_bars(per_gradient),
        }
    return bars


def _merge_crop_box(
    base: CropBox,
    other: CropBox,
    *,
    tighter: bool,
    merge_provenance: bool = False,
) -> CropBox | None:
    """Clamp or raise ``base`` against ``other`` on the same frame dimensions."""
    if tighter:
        left = max(base.left, other.left)
        top = max(base.top, other.top)
        right = min(base.right, other.right)
        bottom = min(base.bottom, other.bottom)
    else:
        left = min(base.left, other.left)
        top = min(base.top, other.top)
        right = max(base.right, other.right)
        bottom = max(base.bottom, other.bottom)
    width, height = base.width, base.height
    if (
        right - left < width * MIN_CONTENT_FRACTION
        or bottom - top < height * MIN_CONTENT_FRACTION
    ):
        return None
    edges = tuple(
        edge
        for edge, cut in (
            ("top", top),
            ("bottom", height - bottom),
            ("left", left),
            ("right", width - right),
        )
        if cut > 0 and (edge in base.chrome or edge in other.chrome)
    )
    prov = (
        tuple(dict.fromkeys((*base.provenance, *other.provenance)))
        if merge_provenance
        else base.provenance
    )
    box = CropBox(
        left=left,
        top=top,
        right=right,
        bottom=bottom,
        width=width,
        height=height,
        chrome=edges,
        provenance=prov,
    )
    return box if box.is_valid() else None


def _order_level_boxes(boxes: dict[str, CropBox | None]) -> dict[str, CropBox | None]:
    """Enforce strict monotonicity ``conservative <= balanced <= aggressive`` on all 4 edges."""
    out = dict(boxes)
    conservative = out["conservative"]
    balanced = out["balanced"]
    aggressive = out["aggressive"]
    if balanced is None and conservative is not None:
        balanced = conservative
    if conservative is not None and balanced is not None:
        conservative = _merge_crop_box(conservative, balanced, tighter=False, merge_provenance=False)
    if balanced is not None:
        if aggressive is None:
            aggressive = balanced
        else:
            raised = _merge_crop_box(aggressive, balanced, tighter=True, merge_provenance=True)
            aggressive = raised if raised is not None else balanced
    out["conservative"] = conservative
    out["balanced"] = balanced
    out["aggressive"] = aggressive
    return out


def _screened(luma):
    """``luma`` shrunk to the quick-check size, like an image's first pass."""
    import numpy as np
    from PIL import Image

    height, width = luma.shape[:2]
    longest = max(width, height)
    if longest <= SCREEN_MAX_SIDE:
        return luma
    scale = SCREEN_MAX_SIDE / longest
    shrunk = Image.fromarray(luma).resize(
        (max(8, round(width * scale)), max(8, round(height * scale))),
        resample=Image.Resampling.BOX,
    )
    return np.asarray(shrunk)


def detect_video_crop_levels(
    path: str | Path,
    *,
    cancelled: Callable[[], bool] | None = None,
    duration: float | None = None,
    width: int | None = None,
    height: int | None = None,
) -> dict[str, CropBox | None]:
    """Suggest the crop for a video at every level: majority bars per level.

    Samples all 5 frames in one batched ``ffmpeg`` decode at screening
    resolution (unless a test monkeypatched ``_video_frame_luma`` /
    ``_video_frame_rgb``), enables flat colour bars, blurred/mirrored bars,
    and temporal-constancy static UI bars behind a lazy Human Guard, and
    keeps every level monotonically ordered with structured provenance.
    """
    empty = {name: None for name in CROP_LEVELS}
    if cancelled and cancelled():
        raise InterruptedError("scan cancelled")
    if not _ffmpeg_available():
        return empty
    if (
        duration is not None
        and duration > 0
        and width is not None
        and width > 0
        and height is not None
        and height > 0
    ):
        video_duration = float(duration)
        width = int(width)
        height = int(height)
    else:
        fast_probe = None
        if (
            _probe_video_stream is _ORIGINAL_PROBE_VIDEO_STREAM
            and _run_cancellable_command is _ORIGINAL_RUN_CANCELLABLE_COMMAND
            and subprocess.run is _ORIGINAL_SUBPROCESS_RUN
        ):
            from .similar_video import _probe_mp4_metadata_fast

            fast_probe = _probe_mp4_metadata_fast(path)
        if fast_probe is not None:
            video_duration, width, height = float(fast_probe[0]), int(fast_probe[1]), int(fast_probe[2])
        else:
            probe = (
                _probe_video_stream(path, cancelled=cancelled)
                if cancelled is not None
                else _probe_video_stream(path)
            )
            if probe is None or not probe["duration"]:
                return empty
            video_duration = float(probe["duration"])
            width, height = probe["width"], probe["height"]
    timestamps = [video_duration * fraction for fraction in VIDEO_SAMPLE_FRACTIONS]

    custom_video_frames = (
        _video_frame_luma is not _DEFAULT_VIDEO_FRAME_LUMA
        or _video_frame_rgb is not _DEFAULT_VIDEO_FRAME_RGB
    )
    batched_rgbs: list | None = None
    native_rgbs: list = []
    if not custom_video_frames:
        batched_rgbs = _decode_video_sample_frames(
            path, timestamps, width, height, cancelled=cancelled, native_out=native_rgbs
        )
        frames = [
            _rgb_to_luma(rgb) if rgb is not None else None
            for rgb in batched_rgbs
        ]
    else:
        raw_lumas = [_video_frame_luma(path, stamp) for stamp in timestamps]
        frames = [
            frame if frame is not None and frame.shape[:2] == (height, width) else None
            for frame in raw_lumas
        ]

    # Early exit when no pictured frames were decoded.
    first_shape = next((f.shape[:2] for f in frames if f is not None), None)
    if first_shape is None:
        return empty
    fh, fw = first_shape

    loose_allowed = _human_guard_available()
    if batched_rgbs is not None:
        screened_rgbs = batched_rgbs
        level_bars, details = _frame_level_bars(
            frames, loose_allowed=loose_allowed, rgbs=batched_rgbs, return_details=True
        )
    else:
        screened_lumas = [_screened(frame) if frame is not None else None for frame in frames]
        screened_bars = _frame_level_bars(screened_lumas, loose_allowed=loose_allowed)
        level_bars, details = _frame_level_bars(
            frames, loose_allowed=loose_allowed, rgbs=None, return_details=True
        )
        if screened_bars["balanced"] is None:
            level_bars["balanced"] = None
            level_bars["conservative"] = None
        if screened_bars["aggressive"] is None:
            level_bars["aggressive"] = None
        screened_rgbs = None

    # The blurred/UI extras scan every sampled frame; on a clean video that
    # is pure waste. The same outer-line peek that screens clean photos
    # gates them: no peeked candidate edge on any frame, no extras scan.
    extras_candidate = any(
        frame is not None and _has_candidate_edge(frame) for frame in frames
    )
    blurred = (
        _detect_blurred_video_bars(frames)
        if (loose_allowed and details["gradient"] is None and extras_candidate)
        else None
    )
    static_ui = (
        _detect_static_video_ui_bars(screened_rgbs, frames)
        if (loose_allowed and screened_rgbs is not None and extras_candidate)
        else None
    )

    if level_bars["aggressive"] is None and blurred is None and static_ui is None:
        return empty

    if cancelled and cancelled():
        raise InterruptedError("scan cancelled")

    extra_bars = _merge_bars_monotone(blurred, static_ui, fw, fh)
    if extra_bars is not None:
        level_bars["balanced"] = _merge_bars_monotone(level_bars["balanced"], extra_bars, fw, fh)
        level_bars["aggressive"] = _merge_bars_monotone(
            level_bars["aggressive"], extra_bars, fw, fh
        )
    if level_bars["conservative"] is not None:
        level_bars["balanced"] = _merge_bars_monotone(
            level_bars["conservative"], level_bars["balanced"], fw, fh
        )
    if level_bars["balanced"] is not None:
        level_bars["aggressive"] = _merge_bars_monotone(
            level_bars["balanced"], level_bars["aggressive"], fw, fh
        )

    # Scale bar coordinates back to native display dimensions (width, height).
    scale_x = width / fw
    scale_y = height / fh

    def to_native(bars):
        if bars is None:
            return None
        t, b, l, r = bars
        if fw == width and fh == height:
            return bars
        return (
            round(t * scale_y),
            round(b * scale_y),
            round(l * scale_x),
            round(r * scale_x),
        )

    native_levels = {name: to_native(level_bars[name]) for name in CROP_LEVELS}
    native_blurred = to_native(blurred)
    native_static_ui = to_native(static_ui)
    native_strict = to_native(details["strict_black"])
    native_has_black = bool(details.get("has_black_bar"))
    native_flat_colour = to_native(details["flat_colour"])
    native_loose_colour = to_native(details["loose_colour"])
    native_gradient = to_native(details["gradient"])
    per_frame_strict_native = [
        to_native(pfs) if pfs is not None else None
        for pfs in details.get("per_frame_strict", [])
    ]

    # Refine downscaled bar boundaries (1080p/4K) at native resolution so
    # letterbox/pillarbox/colour/blurred/UI seams land on exact native pixels
    # instead of +/-2-6px screening quantization.
    if (
        batched_rgbs is not None
        and (fw != width or fh != height)
        and any(
            x is not None and any(x)
            for x in (
                details["strict_black"],
                details["flat_colour"],
                details["loose_colour"],
                details["gradient"],
                blurred,
                static_ui,
                level_bars["aggressive"],
            )
        )
    ):
        if len(native_rgbs) != len(timestamps):
            native_rgbs = _decode_video_sample_frames(
                path, timestamps, width, height, cancelled=cancelled, max_side=None
            )
        if (
            len(native_rgbs) == len(timestamps)
            and any(f is not None and f.shape[:2] == (height, width) for f in native_rgbs)
        ):
            nat_lumas = [
                _rgb_to_luma(rgb) if (rgb is not None and rgb.shape[:2] == (height, width)) else None
                for rgb in native_rgbs
            ]
            has_regular = any(
                x is not None and any(x)
                for x in (
                    details["strict_black"],
                    details["flat_colour"],
                    details["loose_colour"],
                    details["gradient"],
                )
            )
            if has_regular:
                has_colour = (
                    details["flat_colour"] is not None
                    or details["loose_colour"] is not None
                    or details["gradient"] is not None
                )
                has_loose = (
                    level_bars["balanced"] != details["strict_black"]
                    or level_bars["aggressive"] != details["strict_black"]
                )
                refined_bars, refined_details = _frame_level_bars(
                    nat_lumas,
                    loose_allowed=(loose_allowed and (has_loose or has_colour)),
                    rgbs=(native_rgbs if has_colour else None),
                    return_details=True,
                )
                tol_y = max(4, math.ceil(scale_y * 3))
                tol_x = max(4, math.ceil(scale_x * 3))
                edge_tols = (tol_y, tol_y, tol_x, tol_x)
                for name in CROP_LEVELS:
                    est = native_levels[name]
                    ref = refined_bars[name]
                    if est is not None and ref is not None:
                        snapped = tuple(
                            ref[i] if (est[i] > 0 and ref[i] > 0 and abs(ref[i] - est[i]) <= edge_tols[i]) else est[i]
                            for i in range(4)
                        )
                        if (
                            height - snapped[0] - snapped[1] >= height * MIN_CONTENT_FRACTION
                            and width - snapped[2] - snapped[3] >= width * MIN_CONTENT_FRACTION
                        ):
                            native_levels[name] = snapped
                if refined_details["strict_black"] is not None:
                    native_strict = refined_details["strict_black"]
                    per_frame_strict_native = refined_details.get("per_frame_strict", per_frame_strict_native)
                if refined_details.get("has_black_bar"):
                    native_has_black = True
                if refined_details["flat_colour"] is not None:
                    native_flat_colour = refined_details["flat_colour"]
                if refined_details["loose_colour"] is not None:
                    native_loose_colour = refined_details["loose_colour"]
                if refined_details["gradient"] is not None:
                    native_gradient = refined_details["gradient"]

            if native_blurred is not None and any(native_blurred):
                ref_blur = _refine_blurred_seam_native(
                    nat_lumas, native_blurred, scale_x, scale_y, rgbs=native_rgbs
                )
                native_blurred = ref_blur
                for name in ("balanced", "aggressive"):
                    cur = native_levels[name]
                    if cur is not None:
                        # Replace blurred axes with exact native-refined seams.
                        updated = tuple(
                            ref_blur[i] if ref_blur[i] > 0 else cur[i]
                            for i in range(4)
                        )
                        if (
                            height - updated[0] - updated[1] >= height * MIN_CONTENT_FRACTION
                            and width - updated[2] - updated[3] >= width * MIN_CONTENT_FRACTION
                        ):
                            native_levels[name] = updated

            if native_static_ui is not None and any(native_static_ui):
                ref_ui = _refine_static_ui_native(native_rgbs, native_static_ui, scale_y)
                native_static_ui = ref_ui
                for name in ("balanced", "aggressive"):
                    cur = native_levels[name]
                    if cur is not None:
                        updated = tuple(
                            ref_ui[i] if ref_ui[i] > 0 else cur[i]
                            for i in range(4)
                        )
                        if (
                            height - updated[0] - updated[1] >= height * MIN_CONTENT_FRACTION
                            and width - updated[2] - updated[3] >= width * MIN_CONTENT_FRACTION
                        ):
                            native_levels[name] = updated

            if native_levels["conservative"] is not None:
                native_levels["balanced"] = _merge_bars_monotone(
                    native_levels["conservative"], native_levels["balanced"], width, height
                )
            if native_levels["balanced"] is not None:
                native_levels["aggressive"] = _merge_bars_monotone(
                    native_levels["balanced"], native_levels["aggressive"], width, height
                )

    unguarded_levels = dict(native_levels)
    boxes: list[tuple[float, float, float, float]] = []
    # Every video with a candidate is guarded, including all-strict ones: a
    # strict bar can still swallow a thin subject in its first picture
    # lines, and the per-frame clamp below keeps proven strict bars from
    # being vetoed by expansion margin alone.
    if loose_allowed:
        guard_failed = False
        running_agg = native_levels["aggressive"]
        unpatched_guard = (
            _human_guard_boxes is _DEFAULT_HUMAN_GUARD_BOXES
            and _human_guard_boxes_pair is _DEFAULT_HUMAN_GUARD_BOXES_PAIR
        )
        for idx, (stamp, frame) in enumerate(zip(timestamps, frames)):
            if cancelled and cancelled():
                raise InterruptedError("scan cancelled")
            if frame is None:
                guard_failed = True
                continue
            rgb = (
                batched_rgbs[idx]
                if batched_rgbs is not None
                else _video_frame_rgb(path, stamp)
            )
            found = _human_guard_boxes(rgb) if rgb is not None else None
            if found is None:
                guard_failed = True
            else:
                # For real inference, clamp each frame's expanded guard boxes so
                # face-box expansion margin cannot reach into that frame's own
                # proven strict flat black bars (while full-frame shots remain
                # completely unclamped and override majority bars).
                if (
                    unpatched_guard
                    and found
                    and idx < len(per_frame_strict_native)
                    and per_frame_strict_native[idx] is not None
                    and any(per_frame_strict_native[idx])
                ):
                    st, sb, sl, sr = per_frame_strict_native[idx]
                    min_x = sl / width
                    max_x = (width - sr) / width
                    min_y = st / height
                    max_y = (height - sb) / height
                    clamped = []
                    for x0, y0, x1, y1 in found:
                        cx0 = max(x0, min_x)
                        cy0 = max(y0, min_y)
                        cx1 = min(x1, max_x)
                        cy1 = min(y1, max_y)
                        if cx1 > cx0 and cy1 > cy0:
                            clamped.append((cx0, cy0, cx1, cy1))
                    found = clamped
                boxes.extend(found)
                if found and running_agg is not None:
                    running_agg = _guarded_bars(running_agg, found, width, height)
                    if not any(running_agg):
                        # Every edge of every level is already pulled back to 0.
                        return empty
        if guard_failed:
            # Strict fallback honors people from frames whose guard succeeded; drop
            # loose/blurred/UI/colour suggestions that lacked complete guard coverage.
            strict_only = _frame_level_bars(frames, loose_allowed=False, rgbs=None)
            native_levels = {name: to_native(strict_only[name]) for name in CROP_LEVELS}
            unguarded_levels = dict(native_levels)
            native_blurred = None
            native_static_ui = None
            native_flat_colour = None
            native_loose_colour = None
            native_gradient = None
            if native_levels["aggressive"] is None:
                return empty
        if boxes:
            for name in CROP_LEVELS:
                if native_levels[name] is not None:
                    guarded = _guarded_bars(native_levels[name], boxes, width, height)
                    native_levels[name] = guarded if any(guarded) else None
            if native_levels["aggressive"] is None:
                return empty

    def finish(level_name: str, bars) -> CropBox | None:
        if bars is None:
            return None
        top, bottom, left, right = bars
        right, bottom = width - right, height - bottom
        # Round odd edges inward to remove 1px slivers unless doing so would
        # step into a detected person's guard box on that edge.
        left_dir = -1 if (boxes and any(int(x0 * width) < left + 1 for x0, _, _, _ in boxes)) else 1
        top_dir = -1 if (boxes and any(int(y0 * height) < top + 1 for _, y0, _, _ in boxes)) else 1
        right_dir = (
            -1
            if (boxes and any(int(x1 * width + 0.999) > right - 1 for _, _, x1, _ in boxes))
            else 1
        )
        bottom_dir = (
            -1
            if (boxes and any(int(y1 * height + 0.999) > bottom - 1 for _, _, _, y1 in boxes))
            else 1
        )
        # Snap only edges that carry a bar to even coordinates; a zero-bar
        # frame edge keeps its pixel unless the crop dimensions are odd.
        left_e = left + left_dir * (left % 2) if left > 0 else left
        top_e = top + top_dir * (top % 2) if top > 0 else top
        right_e = right - right_dir * (right % 2) if right < width else right
        bottom_e = bottom - bottom_dir * (bottom % 2) if bottom < height else bottom
        shrunk = _even_shrink(left_e, top_e, right_e, bottom_e, boxes, width, height)
        if shrunk is None:
            return None
        left_e, top_e, right_e, bottom_e = shrunk
        tightened_bars, subject_tightened = _tighten_cut(
            (top_e, height - bottom_e, left_e, width - right_e),
            boxes,
            width,
            height,
            level_name,
        )
        if subject_tightened:
            t_top = tightened_bars[0]
            t_bottom = height - tightened_bars[1]
            t_left = tightened_bars[2]
            t_right = width - tightened_bars[3]
            t_shrunk = _even_shrink(t_left, t_top, t_right, t_bottom, boxes, width, height)
            if t_shrunk is not None:
                left_e, top_e, right_e, bottom_e = t_shrunk
            else:
                subject_tightened = False
        if not (left_e or top_e or (width - right_e) or (height - bottom_e)):
            return None
        ui = native_static_ui if level_name != "conservative" else None
        ui_edges: tuple[str, ...] = ()
        if ui is not None:
            ui_edges = tuple(
                edge
                for edge, u_cut, f_cut in (
                    ("top", ui[0], top_e),
                    ("bottom", ui[1], height - bottom_e),
                )
                if u_cut > 0 and f_cut >= u_cut
            )
        blur = native_blurred if level_name != "conservative" else None
        prov_tags: list[str] = []
        if (native_strict is not None and any(native_strict)) or native_has_black:
            prov_tags.append("black_bar")
        if (
            native_flat_colour is not None
            or (level_name != "conservative" and native_gradient is not None)
            or (level_name == "aggressive" and native_loose_colour is not None)
        ):
            prov_tags.append("colour_bar")
        if blur is not None and any(blur):
            prov_tags.append("blurred_bar")
        if ui_edges:
            prov_tags.append("chrome")
        if not prov_tags:
            prov_tags.append("black_bar")
        unguarded = unguarded_levels.get(level_name)
        if (
            not subject_tightened
            and boxes
            and unguarded is not None
            and any(
                u > 0 and s < u
                for u, s in zip(unguarded, (top_e, height - bottom_e, left_e, width - right_e))
            )
        ):
            prov_tags.append("human_guarded")
        if subject_tightened:
            prov_tags.append("subject_tightened")
        box = CropBox(
            left=left_e,
            top=top_e,
            right=right_e,
            bottom=bottom_e,
            width=width,
            height=height,
            chrome=ui_edges,
            provenance=tuple(dict.fromkeys(prov_tags)),
        )
        if not box.is_valid():
            return None
        if box.crop_height < height * MIN_CONTENT_FRACTION:
            return None
        if box.crop_width < width * MIN_CONTENT_FRACTION:
            return None
        return box

    return _order_level_boxes({name: finish(name, native_levels[name]) for name in CROP_LEVELS})


def detect_video_borders(path: str | Path) -> CropBox | None:
    """Suggest the crop for a video: the bars most sampled frames carry."""
    return detect_video_crop_levels(path)["balanced"]


def _needs_border_measure(record: FileRecord, level: str) -> bool:
    """Whether a scan at ``level`` still has to measure ``record``.

    A measurement fills every level at once. Records measured before
    levels existed carry only a balanced verdict: a balanced or
    conservative scan trusts it (balanced-clean settles conservative too)
    and re-measures just the candidates, so the review toggle has their
    other boxes; an aggressive scan cannot trust a balanced "clean" and
    measures everything it has no aggressive verdict for. A dismissal
    settles every level and is never re-measured.
    """
    if record.border_crop == BORDER_DISMISSED:
        return False
    if record.border_signature != BORDER_SIGNATURE:
        return True
    if record.border_levels_signature == BORDER_LEVELS_SIGNATURE:
        return False
    if level == "aggressive":
        return True
    return bool(record.border_crop)  # a candidate: its other levels are wanted


def analyze_borders(
    records: list[FileRecord],
    *,
    level: str = DEFAULT_CROP_LEVEL,
    workers: int = 1,
    progress: Callable[[int, int], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> list[str]:
    """Fill the crop verdicts for every croppable record a scan needs.

    ``level`` is the scan's aggressiveness: it decides which cached
    verdicts are still missing (see :func:`_needs_border_measure`), never
    what gets measured — one measurement computes every level's box.
    Returns per-file error strings.
    """
    level = validate_crop_level(level)
    for record in records:
        if (
            record.border_signature in LEGACY_BORDER_SIGNATURES
            and record.border_crop == BORDER_DISMISSED
        ):
            record.border_signature = BORDER_SIGNATURE  # "no crop" still stands
    # Without ffmpeg a video cannot be checked; leaving its verdict unset
    # (rather than "clean") keeps it eligible once ffmpeg is installed.
    videos_ok = _ffmpeg_available()
    pending = [
        record
        for record in records
        if is_croppable(record)
        and _needs_border_measure(record, level)
        and (record.media_type != MediaType.VIDEO or videos_ok)
    ]
    if not pending:
        return []

    def analyze(record: FileRecord) -> str | None:
        if cancelled and cancelled():
            raise InterruptedError("scan cancelled")
        try:
            if record.media_type == MediaType.VIDEO:
                video_kwargs: dict[str, Any] = {}
                if cancelled is not None:
                    video_kwargs["cancelled"] = cancelled
                if (
                    record.duration
                    and record.duration > 0
                    and record.width
                    and record.width > 0
                    and record.height
                    and record.height > 0
                ):
                    video_kwargs["duration"] = record.duration
                    video_kwargs["width"] = record.width
                    video_kwargs["height"] = record.height
                boxes = detect_video_crop_levels(record.path, **video_kwargs)
                if not (record.width and record.height):
                    first_box = next((b for b in boxes.values() if b is not None), None)
                    if first_box is not None and first_box.width > 0 and first_box.height > 0:
                        record.width = int(first_box.width)
                        record.height = int(first_box.height)
            else:
                dims_out: list[tuple[int, int]] = []
                if detect_crop_levels is _DEFAULT_DETECT_CROP_LEVELS:
                    boxes = detect_crop_levels(
                        record.path,
                        cancelled=cancelled,
                        _dims_out=dims_out,
                    )
                else:
                    boxes = (
                        detect_crop_levels(record.path, cancelled=cancelled)
                        if cancelled is not None
                        else detect_crop_levels(record.path)
                    )
                if not (record.width and record.height):
                    if dims_out:
                        record.width, record.height = dims_out[0]
                    else:
                        first_box = next((b for b in boxes.values() if b is not None), None)
                        if first_box is not None and first_box.width > 0 and first_box.height > 0:
                            record.width = int(first_box.width)
                            record.height = int(first_box.height)
        except InterruptedError:
            raise
        except Exception as exc:
            return f"border check failed for {record.path}: {exc}"

        def encode(name: str) -> str:
            box = boxes[name]
            return box.encode() if box else ""

        record.border_crop = encode("balanced")
        record.border_signature = BORDER_SIGNATURE
        record.border_crop_conservative = encode("conservative")
        record.border_crop_aggressive = encode("aggressive")
        record.border_levels_signature = BORDER_LEVELS_SIGNATURE
        return None

    global _cv_parallel_depth
    n_workers = max(1, min(workers, len(pending)))
    if n_workers > 1:
        with _cv_pool_lock:
            _cv_parallel_depth += 1
    try:
        results = map_parallel(
            analyze,
            pending,
            workers=n_workers,
            progress=progress,
            cancelled=cancelled,
        )
    finally:
        if n_workers > 1:
            with _cv_pool_lock:
                _cv_parallel_depth = max(0, _cv_parallel_depth - 1)
    return [error for error in results if error]


@dataclass
class CropOutcome:
    path: str
    original_in_trash: str | None
    size: int
    width: int
    height: int
    stat: os.stat_result


_STD_LUMA_Q50 = (
    16, 11, 10, 16, 24, 40, 51, 61,
    12, 12, 14, 19, 26, 58, 60, 55,
    14, 13, 16, 24, 40, 57, 69, 56,
    14, 17, 22, 29, 51, 87, 80, 62,
    18, 22, 37, 56, 68, 109, 103, 77,
    24, 35, 55, 64, 81, 104, 113, 92,
    49, 64, 78, 87, 103, 121, 120, 101,
    72, 92, 95, 98, 112, 100, 103, 99,
)
_EXIF_PIXEL_DIM_TAGS = (0xA002, 0xA003, 0x0100, 0x0101)
_TIFF_SKIP_TAGS = frozenset({
    256, 257, 258, 259, 262, 273, 274, 277, 278, 279, 284,
    317, 322, 323, 324, 325, 338, 347, 513, 514,
    34665, 34853, 40962, 40963,
})


@functools.cache
def _ijg_luma_tables() -> tuple[tuple[int, tuple[int, ...]], ...]:
    tables = []
    for q in range(1, 101):
        scale = 5000 // q if q < 50 else 200 - 2 * q
        table = tuple(max(1, min(255, (base * scale + 50) // 100)) for base in _STD_LUMA_Q50)
        tables.append((q, table))
    return tuple(tables)


def _estimate_jpeg_quality(source) -> int:
    """Estimate source JPEG quality from its luma quantization table."""
    qtables = getattr(source, "quantization", None) or {}
    luma_q = qtables.get(0)
    if not luma_q or len(luma_q) != 64:
        return JPEG_SAVE_QUALITY
    best_q = JPEG_SAVE_QUALITY
    best_err = None
    for q, table in _ijg_luma_tables():
        err = sum(abs(a - b) for a, b in zip(luma_q, table))
        if best_err is None or err < best_err:
            best_err = err
            best_q = q
            if err == 0:
                break
    return max(50, min(96, best_q))


def _sanitize_exif(upright, source=None) -> bytes | None:
    """Serialize EXIF reset to upright with stale Pixel*Dimension and IFD1 removed."""
    try:
        exif = upright.getexif()
        if not exif and source is not None:
            exif = source.getexif()
        if not exif:
            return None
        exif[0x0112] = 1
        for tag in (*_EXIF_PIXEL_DIM_TAGS, 0x0201, 0x0202):
            exif.pop(tag, None)
        if 0x8769 in exif:
            sub = exif.get_ifd(0x8769)
            for tag in _EXIF_PIXEL_DIM_TAGS:
                sub.pop(tag, None)
        ifds = getattr(exif, "_ifds", None)
        if isinstance(ifds, dict):
            ifds.pop(1, None)
        ifd1 = exif.get_ifd(1)
        if ifd1:
            ifd1.clear()
        return exif.tobytes()
    except Exception:
        return None


def _is_lossless_webp(path: Path) -> bool:
    """True when ``path`` holds a WebP VP8L lossless bitstream without lossy VP8."""
    try:
        with path.open("rb") as fh:
            head = fh.read(4096)
    except OSError:
        return False
    return b"VP8L" in head and b"VP8 " not in head


def _jpeg_app13_segment(source) -> bytes | None:
    payload = (getattr(source, "app", None) or {}).get("APP13")
    if not isinstance(payload, (bytes, bytearray)) or not payload:
        return None
    raw = bytes(payload)
    if len(raw) + 2 > 0xFFFF:
        return None
    return b"\xff\xed" + (len(raw) + 2).to_bytes(2, "big") + raw


def _png_info_from_source(source):
    from PIL import PngImagePlugin

    pnginfo = PngImagePlugin.PngInfo()
    has_entries = False
    has_xmp = False
    text = getattr(source, "text", None) or {}
    for key, value in text.items():
        if key in ("icc_profile", "exif") or not isinstance(value, str):
            continue
        if key.lower() == "xml:com.adobe.xmp" or not value.isascii():
            pnginfo.add_itxt(key, value)
        else:
            pnginfo.add_text(key, value)
        has_entries = True
        if key.lower() == "xml:com.adobe.xmp":
            has_xmp = True
    xmp = source.info.get("xmp")
    if xmp and not has_xmp:
        xmp_text = xmp.decode("utf-8", errors="replace") if isinstance(xmp, bytes) else str(xmp)
        pnginfo.add_itxt("XML:com.adobe.xmp", xmp_text)
        has_entries = True
    return pnginfo if has_entries else None


def _tiff_info_from_source(upright, source):
    from PIL.TiffImagePlugin import ImageFileDirectory_v2

    ifd = ImageFileDirectory_v2()
    has_entries = False
    try:
        exif = upright.getexif() or source.getexif()
    except Exception:
        exif = None
    if exif:
        for tag, value in exif.items():
            if tag in _TIFF_SKIP_TAGS:
                continue
            if isinstance(value, (dict, list, tuple)):
                continue
            ifd[tag] = value
            has_entries = True
    tag_v2 = getattr(source, "tag_v2", None)
    for meta_tag in (700, 33723, 34377):
        if tag_v2 is not None and meta_tag in tag_v2:
            val = tag_v2[meta_tag]
            if isinstance(val, (bytes, str)):
                ifd[meta_tag] = val.encode("utf-8") if (meta_tag == 700 and isinstance(val, str)) else val
                has_entries = True
    xmp = source.info.get("xmp")
    if xmp and 700 not in ifd:
        ifd[700] = xmp if isinstance(xmp, bytes) else str(xmp).encode("utf-8")
        has_entries = True
    return ifd if has_entries else None


def _splice_jpeg_exif(jpeg_bytes: bytes, exif_bytes: bytes | None) -> bytes:
    """Replace any Exif APP1 segment in ``jpeg_bytes`` with ``exif_bytes``, keeping ICC/XMP/IPTC."""
    if not jpeg_bytes.startswith(b"\xff\xd8"):
        return jpeg_bytes
    out = [b"\xff\xd8"]
    if exif_bytes:
        out.append(b"\xff\xe1" + (len(exif_bytes) + 2).to_bytes(2, "big") + exif_bytes)
    pos = 2
    n = len(jpeg_bytes)
    while pos < n:
        if jpeg_bytes[pos] != 0xFF:
            out.append(jpeg_bytes[pos:])
            break
        while pos < n and jpeg_bytes[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = jpeg_bytes[pos]
        pos += 1
        if marker == 0xDA or marker == 0xD9:
            out.append(b"\xff" + bytes([marker]) + jpeg_bytes[pos:])
            break
        if marker == 0x00 or (0xD0 <= marker <= 0xD7):
            out.append(b"\xff" + bytes([marker]))
            continue
        if pos + 2 > n:
            out.append(b"\xff" + bytes([marker]) + jpeg_bytes[pos:])
            break
        seg_len = int.from_bytes(jpeg_bytes[pos : pos + 2], "big")
        if seg_len < 2 or pos + seg_len > n:
            out.append(jpeg_bytes[pos - 2 :])
            break
        payload = jpeg_bytes[pos + 2 : pos + seg_len]
        if marker == 0xE1 and payload.startswith(b"Exif\x00\x00"):
            pos += seg_len
            continue
        out.append(b"\xff" + bytes([marker]) + jpeg_bytes[pos : pos + seg_len])
        pos += seg_len
    return b"".join(out)


def _try_lossless_jpegtran(
    path: Path,
    box: CropBox,
    destination: Path,
    *,
    upright_already: bool,
    sampling: int,
    progressive: bool,
    exif_bytes: bytes | None,
    orientation: int = 1,
) -> bool:
    """Attempt lossless MCU-aligned crop with ``jpegtran`` (including 90/180/270 EXIF rotation)."""
    jpegtran = shutil.which("jpegtran")
    if not jpegtran:
        return False
    rotate_deg = {1: 0, 3: 180, 6: 90, 8: 270}.get(orientation)
    if not upright_already and rotate_deg is None:
        return False
    if upright_already:
        rotate_deg = 0
    mcu_w, mcu_h = {0: (8, 8), 1: (16, 8), 2: (16, 16)}.get(sampling, (16, 16))
    if rotate_deg in (90, 270):
        mcu_w, mcu_h = mcu_h, mcu_w
    if box.left % mcu_w != 0 or box.top % mcu_h != 0:
        return False
    input_bytes: bytes | None = None
    if rotate_deg:
        rot_cmd = [
            jpegtran,
            "-perfect",
            "-copy",
            "all",
            "-rotate",
            str(rotate_deg),
            str(path),
        ]
        try:
            rot_res = subprocess.run(rot_cmd, capture_output=True, timeout=60, check=False)
        except Exception:
            return False
        if rot_res.returncode != 0 or not rot_res.stdout.startswith(b"\xff\xd8"):
            return False
        input_bytes = rot_res.stdout
    cmd = [
        jpegtran,
        "-perfect",
        "-optimize",
        "-copy",
        "all",
    ]
    if progressive:
        cmd.append("-progressive")
    cmd.extend([
        "-crop",
        f"{box.crop_width}x{box.crop_height}+{box.left}+{box.top}",
    ])
    if input_bytes is None:
        cmd.append(str(path))
    try:
        res = subprocess.run(
            cmd, input=input_bytes, capture_output=True, timeout=60, check=False
        )
    except Exception:
        return False
    if res.returncode != 0 or not res.stdout.startswith(b"\xff\xd8"):
        return False
    cleaned = _splice_jpeg_exif(res.stdout, exif_bytes)
    try:
        destination.write_bytes(cleaned)
        from PIL import Image, ImageOps

        with Image.open(destination) as check:
            written = ImageOps.exif_transpose(check).size
        if written == (box.crop_width, box.crop_height):
            return True
    except Exception:
        pass
    destination.unlink(missing_ok=True)
    return False


def _save_kwargs(source, upright, image_format: str, *, path: Path | None = None) -> dict:
    """Save options keeping format, color profile, XMP/IPTC/PNG/TIFF metadata, and quality."""
    kwargs: dict = {}
    icc = source.info.get("icc_profile")
    if icc:
        kwargs["icc_profile"] = icc
    dpi = source.info.get("dpi")
    if dpi:
        kwargs["dpi"] = dpi
    exif_bytes = _sanitize_exif(upright, source)
    if exif_bytes:
        kwargs["exif"] = exif_bytes
    xmp = source.info.get("xmp")
    if xmp:
        kwargs["xmp"] = xmp if isinstance(xmp, bytes) else str(xmp).encode("utf-8")

    if image_format == "JPEG":
        from PIL import JpegImagePlugin

        kwargs["quality"] = _estimate_jpeg_quality(source)
        sampling = JpegImagePlugin.get_sampling(source)
        if sampling != -1:
            kwargs["subsampling"] = sampling
        if source.info.get("progressive") or source.info.get("progression"):
            kwargs["progressive"] = True
        app13 = _jpeg_app13_segment(source)
        if app13:
            kwargs["extra"] = app13
    elif image_format == "PNG":
        kwargs.pop("xmp", None)
        pnginfo = _png_info_from_source(source)
        if pnginfo is not None:
            kwargs["pnginfo"] = pnginfo
    elif image_format == "WEBP":
        if path is not None and _is_lossless_webp(path):
            kwargs["lossless"] = True
        else:
            kwargs["quality"] = LOSSY_SAVE_QUALITY
    elif image_format in ("HEIF", "AVIF"):
        kwargs["quality"] = LOSSY_SAVE_QUALITY
    elif image_format == "TIFF":
        compression = source.info.get("compression")
        tiffinfo = _tiff_info_from_source(upright, source)
        if tiffinfo is not None:
            kwargs["tiffinfo"] = tiffinfo
        kwargs.pop("xmp", None)
        if compression and compression != "raw":
            kwargs["compression"] = compression
            # libtiff rejects sub-IFD dicts from raw EXIF on compressed TIFFs; tiffinfo keeps IFD0/XMP/IPTC.
            kwargs.pop("exif", None)
    elif image_format == "BMP":
        kwargs.pop("exif", None)
        kwargs.pop("icc_profile", None)
        kwargs.pop("xmp", None)
    return kwargs


def write_cropped_copy(path: Path, box: CropBox, destination: Path) -> tuple[int, int]:
    """Write ``path`` cropped to ``box`` at ``destination``; return its size."""
    from PIL import Image, ImageOps

    _register_heif()
    with Image.open(path) as source:
        if getattr(source, "is_animated", False) or getattr(source, "n_frames", 1) > 1:
            raise ValueError("cannot crop multi-frame or animated image without discarding frames")
        image_format = source.format or ""
        try:
            orient = source.getexif().get(0x0112, 1)
        except Exception:
            orient = 1
        upright = ImageOps.exif_transpose(source)
        upright.load()
        if upright.size != (box.width, box.height):
            raise ValueError(
                "image dimensions changed since the scan "
                f"({box.width}×{box.height} -> {upright.size[0]}×{upright.size[1]})"
            )
        kwargs = _save_kwargs(source, upright, image_format, path=path)
        if image_format == "JPEG":
            from PIL import JpegImagePlugin

            sampling = JpegImagePlugin.get_sampling(source)
            progressive = bool(source.info.get("progressive") or source.info.get("progression"))
            if _try_lossless_jpegtran(
                path,
                box,
                destination,
                upright_already=(orient in (1, None)),
                sampling=sampling,
                progressive=progressive,
                exif_bytes=kwargs.get("exif"),
                orientation=int(orient or 1),
            ):
                return box.crop_width, box.crop_height
        cropped = upright.crop((box.left, box.top, box.right, box.bottom))
    if not image_format:
        raise ValueError("unrecognized image format")
    cropped.save(destination, format=image_format, **kwargs)
    with Image.open(destination) as check:
        written = ImageOps.exif_transpose(check).size
    if written != (box.crop_width, box.crop_height):
        raise ValueError(
            f"cropped file has unexpected dimensions {written[0]}×{written[1]}"
        )
    return written


@functools.cache
def _ffmpeg_encoders() -> frozenset[str]:
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except Exception:
        return frozenset()
    names = set()
    for line in (result.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].startswith("V"):
            names.add(parts[1])
    return frozenset(names)


def _video_color_args(probe: dict) -> list[str]:
    """HDR / wide-gamut color signaling options preserved from source probe."""
    args: list[str] = []
    for key, flag in (
        ("color_primaries", "-color_primaries"),
        ("color_trc", "-color_trc"),
        ("color_space", "-colorspace"),
        ("color_range", "-color_range"),
    ):
        val = (probe.get(key) or "").strip()
        if val and val.lower() != "unknown":
            args.extend([flag, val])
    return args


def _video_mux_args(suffix: str) -> list[str]:
    """Container-specific muxer options (``-movflags`` only on MP4/MOV/M4V)."""
    if suffix.lower() in (".mp4", ".mov", ".m4v"):
        return ["-movflags", "+faststart+use_metadata_tags"]
    return []


def _video_encoder_args(
    probe: dict,
    *,
    suffix: str = ".mp4",
    prefer_hw: bool = True,
) -> tuple[list[str], bool]:
    """Encoder options keeping codec family, bit depth, and WebM/macOS VideoToolbox support.

    Returns ``(args, is_hw_encoder)`` so callers can fall back cleanly to
    software encoding if hardware initialization rejects dimensions or flags.
    """
    encoders = _ffmpeg_encoders()
    suffix_l = suffix.lower()
    pix_fmt = probe["pix_fmt"]
    ten_bit = "10" in pix_fmt or "12" in pix_fmt

    if suffix_l == ".webm":
        if "libvpx-vp9" in encoders:
            pixel = "yuv420p10le" if ten_bit else "yuv420p"
            return (["-c:v", "libvpx-vp9", "-crf", "30", "-b:v", "0", "-pix_fmt", pixel], False)
        if "libvpx" in encoders:
            return (["-c:v", "libvpx", "-crf", "24", "-b:v", "0", "-pix_fmt", "yuv420p"], False)
        raise RuntimeError("ffmpeg WebM encoder (libvpx-vp9/libvpx) is not available")

    use_hevc = probe["codec_name"] == "hevc" or ten_bit
    if (
        prefer_hw
        and sys.platform == "darwin"
        and not os.environ.get("DEDUPE_DISABLE_HWACCEL")
        and suffix_l not in (".avi",)
    ):
        hw_enc = "hevc_videotoolbox" if use_hevc else "h264_videotoolbox"
        if hw_enc in encoders:
            pixel = "p010le" if ten_bit else "yuv420p"
            extra = ["-tag:v", "hvc1"] if use_hevc else []
            return (["-c:v", hw_enc, "-q:v", "65", "-pix_fmt", pixel, *extra], True)

    if use_hevc:
        encoder, crf = "libx265", VIDEO_HEVC_CRF
        args = ["-tag:v", "hvc1"]
        pixel = "yuv420p10le" if ten_bit else "yuv420p"
    else:
        encoder, crf, args, pixel = "libx264", VIDEO_H264_CRF, [], "yuv420p"
    if encoder not in encoders:
        raise RuntimeError(f"ffmpeg encoder {encoder} is not available")
    return (
        ["-c:v", encoder, "-crf", str(crf), "-preset", "medium", "-pix_fmt", pixel, *args],
        False,
    )


def _run_video_encode(
    command: list[str],
    *,
    duration: float | None,
    timeout: float,
    destination: Path,
    progress_cb: Callable[[float], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> tuple[int, str]:
    """Execute a video re-encode command, streaming progress and supporting cancel."""
    import time

    if cancelled and cancelled():
        raise InterruptedError("crop cancelled")
    if progress_cb is None and cancelled is None:
        res = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)
        return res.returncode, res.stderr or ""

    prog_cmd = [*command[:-2], "-progress", "pipe:1", *command[-2:]]
    proc = subprocess.Popen(
        prog_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace"
    )
    err_lines: list[str] = []

    def drain_err():
        assert proc.stderr is not None
        err_lines.append(proc.stderr.read())

    t_err = threading.Thread(target=drain_err, daemon=True)
    t_err.start()
    deadline = time.monotonic() + timeout
    assert proc.stdout is not None
    try:
        while True:
            if cancelled and cancelled():
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
                destination.unlink(missing_ok=True)
                raise InterruptedError("crop cancelled")
            if time.monotonic() > deadline:
                proc.kill()
                proc.wait(timeout=2)
                raise subprocess.TimeoutExpired(command, timeout)
            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None:
                    break
                time.sleep(0.02)
                continue
            if progress_cb and duration and line.startswith("out_time_us="):
                try:
                    us = int(line.split("=", 1)[1].strip())
                    progress_cb(max(0.0, min(1.0, (us / 1_000_000.0) / duration)))
                except (ValueError, ZeroDivisionError):
                    pass
    finally:
        proc.stdout.close()
        t_err.join(timeout=5)
    rc = proc.wait(timeout=10)
    if rc == 0 and progress_cb is not None:
        progress_cb(1.0)
    return rc, "".join(err_lines)


def _video_vf_arg(box: CropBox, probe: dict) -> str:
    """Video crop filter plus ``setparams`` to preserve HDR signaling in bitstreams."""
    vf = f"crop={box.crop_width}:{box.crop_height}:{box.left}:{box.top}"
    params: list[str] = []
    for key, param in (
        ("color_primaries", "color_primaries"),
        ("color_trc", "color_trc"),
        ("color_space", "colorspace"),
        ("color_range", "range"),
    ):
        val = (probe.get(key) or "").strip()
        if val and val.lower() != "unknown":
            params.append(f"{param}={val}")
    if params:
        vf += ",setparams=" + ":".join(params)
    return vf


def write_cropped_video_copy(
    path: Path,
    box: CropBox,
    destination: Path,
    *,
    progress_cb: Callable[[float], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> tuple[int, int]:
    """Write ``path`` re-encoded cropped to ``box`` at ``destination``.

    Preserves display orientation, VFR frame timing (with ``-vsync passthrough``
    fallback on older ffmpeg), HDR color signaling, QuickTime/container tags,
    audio/subtitles, and uses macOS VideoToolbox with automatic software
    fallback. Honors optional ``progress_cb`` and ``cancelled``.
    """
    if cancelled and cancelled():
        raise InterruptedError("crop cancelled")
    if not _ffmpeg_available():
        raise RuntimeError("ffmpeg/ffprobe not available")
    probe = _probe_video_stream(path)
    if probe is None:
        raise ValueError("could not read the video stream")
    if (probe["width"], probe["height"]) != (box.width, box.height):
        raise ValueError(
            "video dimensions changed since the scan "
            f"({box.width}×{box.height} -> {probe['width']}×{probe['height']})"
        )
    suffix = destination.suffix or Path(path).suffix
    color_args = _video_color_args(probe)
    mux_args = _video_mux_args(suffix)
    vf_arg = _video_vf_arg(box, probe)
    timeout = max(600.0, (probe["duration"] or 60.0) * 30 + 300)

    def build_command(*, prefer_hw: bool) -> tuple[list[str], bool]:
        enc_args, is_hw = _video_encoder_args(probe, suffix=suffix, prefer_hw=prefer_hw)
        cmd = [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-i", str(path),
            "-map", "0:v:0", "-map", "0:a?", "-map", "0:s?",
            "-vf", vf_arg,
            "-fps_mode", "passthrough",
            *enc_args,
            *color_args,
            "-c:a", "copy", "-c:s", "copy",
            "-map_metadata", "0", *mux_args,
            "-y", str(destination),
        ]
        return cmd, is_hw

    command, is_hw = build_command(prefer_hw=True)
    try:
        rc, stderr = _run_video_encode(
            command,
            duration=probe["duration"],
            timeout=timeout,
            destination=destination,
            progress_cb=progress_cb,
            cancelled=cancelled,
        )
        if rc != 0 and "fps_mode" in stderr.lower():
            command = _replace_fps_mode_legacy(command)
            rc, stderr = _run_video_encode(
                command,
                duration=probe["duration"],
                timeout=timeout,
                destination=destination,
                progress_cb=progress_cb,
                cancelled=cancelled,
            )
        if rc != 0 and is_hw:
            command, _ = build_command(prefer_hw=False)
            rc, stderr = _run_video_encode(
                command,
                duration=probe["duration"],
                timeout=timeout,
                destination=destination,
                progress_cb=progress_cb,
                cancelled=cancelled,
            )
            if rc != 0 and "fps_mode" in stderr.lower():
                command = _replace_fps_mode_legacy(command)
                rc, stderr = _run_video_encode(
                    command,
                    duration=probe["duration"],
                    timeout=timeout,
                    destination=destination,
                    progress_cb=progress_cb,
                    cancelled=cancelled,
                )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("video re-encode timed out") from exc
    if rc != 0:
        tail = stderr.strip().splitlines()
        detail = tail[-1] if tail else f"ffmpeg exited {rc}"
        raise RuntimeError(f"ffmpeg could not crop the video: {detail}")
    written = _probe_video_stream(destination)
    if written is None:
        raise ValueError("cropped video could not be read back")
    if (written["width"], written["height"]) != (box.crop_width, box.crop_height):
        raise ValueError(
            "cropped file has unexpected dimensions "
            f"{written['width']}×{written['height']}"
        )
    if (
        probe["duration"] and written["duration"]
        and abs(written["duration"] - probe["duration"]) > max(2.0, probe["duration"] * 0.05)
    ):
        raise ValueError("cropped video has an unexpected duration")
    return written["width"], written["height"]


# --- locked files and file metadata ---------------------------------------
#
# Finder's "Locked" checkbox sets the user-immutable flag (uchg). A locked file
# can be neither moved to the Trash nor replaced, and a locked folder accepts
# no new entries, so a crop lifts the owner's lock for the moment it needs and
# puts it back. The system-immutable flags (schg) need an administrator and
# are refused with a clear reason instead.

USER_LOCK_FLAGS = getattr(stat, "UF_IMMUTABLE", 0) | getattr(stat, "UF_APPEND", 0)
SYSTEM_LOCK_FLAGS = getattr(stat, "SF_IMMUTABLE", 0) | getattr(stat, "SF_APPEND", 0)

# Extended attributes that describe the old file rather than the picture:
# kernel and privacy bookkeeping, iCloud's per-item identity, compression, and
# a resource fork (which may hold a custom icon of the uncropped image).
_SKIPPED_XATTR_PREFIXES = (
    "com.apple.provenance",
    "com.apple.macl",
    "com.apple.rootless",
    "com.apple.decmpfs",
    "com.apple.ResourceFork",
    "com.apple.fileprovider.",
)
_XATTR_NOFOLLOW = 0x0001


def file_flags(path: str | Path) -> int:
    """BSD file flags of ``path`` itself (0 where the platform has none)."""
    return int(getattr(os.lstat(path), "st_flags", 0))


def set_file_flags(path: str | Path, flags: int) -> None:
    if hasattr(os, "chflags"):
        os.chflags(path, flags, follow_symlinks=False)


def _refuse_system_lock(path: Path, flags: int) -> None:
    if flags & SYSTEM_LOCK_FLAGS:
        raise PermissionError(
            errno.EPERM,
            "locked by the system (schg); only an administrator can unlock it",
            str(path),
        )


def _relock(path: Path, lock_bits: int) -> None:
    """Put back a lifted lock; best effort, since the edit itself succeeded."""
    if not lock_bits:
        return
    with contextlib.suppress(OSError):
        set_file_flags(path, file_flags(path) | lock_bits)


@contextlib.contextmanager
def editable_folder(folder: Path) -> Iterator[None]:
    """Let entries be added to and renamed in ``folder`` for the duration.

    Lifts a Finder lock and adds the owner's write bit when either is missing,
    then restores both exactly as they were.
    """
    st = os.lstat(folder)
    flags = int(getattr(st, "st_flags", 0))
    _refuse_system_lock(folder, flags)
    lock_bits = flags & USER_LOCK_FLAGS
    mode = stat.S_IMODE(st.st_mode)
    add_write = not mode & stat.S_IWUSR
    if lock_bits:
        set_file_flags(folder, flags & ~lock_bits)
    try:
        if add_write:
            os.chmod(folder, mode | stat.S_IWUSR)
        yield
    finally:
        if add_write:
            with contextlib.suppress(OSError):
                os.chmod(folder, mode)
        _relock(folder, lock_bits)


def _unlock_file(path: Path) -> int:
    """Lift a Finder lock from ``path``; return the lock bits that were lifted."""
    flags = file_flags(path)
    _refuse_system_lock(path, flags)
    lock_bits = flags & USER_LOCK_FLAGS
    if lock_bits:
        set_file_flags(path, flags & ~lock_bits)
    return lock_bits


@functools.cache
def _darwin_libc():
    libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.dylib", use_errno=True)
    libc.listxattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int]
    libc.listxattr.restype = ctypes.c_ssize_t
    libc.getxattr.argtypes = [
        ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t,
        ctypes.c_uint32, ctypes.c_int,
    ]
    libc.getxattr.restype = ctypes.c_ssize_t
    libc.setxattr.argtypes = [
        ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t,
        ctypes.c_uint32, ctypes.c_int,
    ]
    libc.setxattr.restype = ctypes.c_int
    return libc


def _list_xattrs(path: Path) -> list[str]:
    if hasattr(os, "listxattr"):
        return os.listxattr(path, follow_symlinks=False)
    if sys.platform != "darwin":
        return []
    libc = _darwin_libc()
    raw = os.fsencode(path)
    size = libc.listxattr(raw, None, 0, _XATTR_NOFOLLOW)
    if size <= 0:
        return []
    buffer = ctypes.create_string_buffer(size)
    size = libc.listxattr(raw, buffer, size, _XATTR_NOFOLLOW)
    if size <= 0:
        return []
    return [os.fsdecode(name) for name in buffer.raw[:size].split(b"\0") if name]


def _get_xattr(path: Path, name: str) -> bytes:
    if hasattr(os, "getxattr"):
        return os.getxattr(path, name, follow_symlinks=False)
    libc = _darwin_libc()
    raw, key = os.fsencode(path), os.fsencode(name)
    size = libc.getxattr(raw, key, None, 0, 0, _XATTR_NOFOLLOW)
    if size < 0:
        raise OSError(ctypes.get_errno(), "getxattr failed", str(path))
    buffer = ctypes.create_string_buffer(max(size, 1))
    size = libc.getxattr(raw, key, buffer, size, 0, _XATTR_NOFOLLOW)
    if size < 0:
        raise OSError(ctypes.get_errno(), "getxattr failed", str(path))
    return buffer.raw[:size]


def _set_xattr(path: Path, name: str, value: bytes) -> None:
    if hasattr(os, "setxattr"):
        os.setxattr(path, name, value, follow_symlinks=False)
        return
    libc = _darwin_libc()
    if libc.setxattr(os.fsencode(path), os.fsencode(name), value, len(value), 0,
                     _XATTR_NOFOLLOW) != 0:
        raise OSError(ctypes.get_errno(), "setxattr failed", str(path))


def copy_xattrs(source: Path, destination: Path) -> list[str]:
    """Copy ``source``'s extended attributes onto ``destination``.

    Finder tags and colour labels, "Where from" download URLs, and quarantine
    state survive the rewrite. Bookkeeping attributes are skipped, and one
    attribute the system refuses never blocks the rest. Returns the names copied.
    """
    copied: list[str] = []
    try:
        names = _list_xattrs(source)
    except OSError:
        return copied
    for name in names:
        if name.startswith(_SKIPPED_XATTR_PREFIXES):
            continue
        try:
            _set_xattr(destination, name, _get_xattr(source, name))
        except OSError:
            continue
        copied.append(name)
    return copied


def crop_file_in_place(
    record: FileRecord,
    box: CropBox,
    *,
    send_to_trash: Callable[[Path], Path | None],
    progress_cb: Callable[[float], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> CropOutcome:
    """Replace ``record``'s file with its cropped version; original to Trash.

    The cropped image is written and verified beside the original first, the
    original is moved to the system Trash, and the cropped file then takes
    its place. The original's permissions, timestamps, extended attributes,
    and file flags carry over, so date-sorted folders keep their order, hidden
    files stay hidden, and a Finder-locked file comes back locked. Any failure
    before the swap leaves the original untouched; a failure during the swap
    moves it back (with ``shutil.move`` fallback across filesystems on ``EXDEV``).
    """
    if cancelled and cancelled():
        raise InterruptedError("crop cancelled")
    original = Path(record.path)
    before = os.lstat(original)
    flags = int(getattr(before, "st_flags", 0))
    _refuse_system_lock(original, flags)
    with editable_folder(original.parent):
        temp = original.with_name(
            f".{original.stem}.dedupe-crop-{uuid.uuid4().hex[:8]}{original.suffix}"
        )
        try:
            if record.media_type == MediaType.VIDEO:
                width, height = write_cropped_video_copy(
                    original, box, temp, progress_cb=progress_cb, cancelled=cancelled
                )
            else:
                width, height = write_cropped_copy(original, box, temp)
                if progress_cb is not None:
                    progress_cb(1.0)
            copy_xattrs(original, temp)
            os.chmod(temp, stat.S_IMODE(before.st_mode))
            os.utime(temp, ns=(before.st_atime_ns, before.st_mtime_ns))
        except BaseException:
            temp.unlink(missing_ok=True)
            raise

        lock_bits = _unlock_file(original)
        try:
            trashed = send_to_trash(original)
        except BaseException:
            temp.unlink(missing_ok=True)
            _relock(original, lock_bits)
            raise
        try:
            os.replace(temp, original)
        except BaseException:
            if trashed is not None and Path(trashed).is_file() and not original.exists():
                try:
                    os.replace(trashed, original)
                except OSError as exc:
                    if exc.errno != errno.EXDEV:
                        raise
                    shutil.move(str(trashed), str(original))
                _relock(original, lock_bits)
            temp.unlink(missing_ok=True)
            raise
        # Flags go on last: a locked file could not have been renamed into place.
        if flags:
            with contextlib.suppress(OSError):
                set_file_flags(original, flags)
    after = os.lstat(original)
    return CropOutcome(
        path=str(original),
        original_in_trash=str(trashed) if trashed is not None else None,
        size=int(after.st_size),
        width=width,
        height=height,
        stat=after,
    )


def restore_original_in_place(
    path: str | Path,
    original_in_trash: str | Path,
    *,
    send_to_trash: Callable[[Path], Path | None],
) -> os.stat_result:
    """Undo a crop: the cropped file goes to the Trash, the original comes back.

    The cropped file's current flags — including a Finder lock, whether it
    carried over from the original or was set after the crop — are applied to
    the restored original. Returns the restored file's stat.
    """
    current = Path(path)
    backup = Path(original_in_trash)
    flags = file_flags(current)
    _refuse_system_lock(current, flags)
    with editable_folder(current.parent):
        lock_bits = _unlock_file(current)
        try:
            cropped_copy = send_to_trash(current)
        except BaseException:
            _relock(current, lock_bits)
            raise
        try:
            # The Trash copy was unlocked on its way out; clear any lock set since.
            backup_lock = file_flags(backup) & USER_LOCK_FLAGS
            if backup_lock:
                set_file_flags(backup, file_flags(backup) & ~backup_lock)
            shutil.move(str(backup), str(current))
        except BaseException:
            if cropped_copy is not None and not current.exists():
                shutil.move(str(cropped_copy), str(current))
                _relock(current, lock_bits)
            raise
        if flags:
            with contextlib.suppress(OSError):
                set_file_flags(current, flags)
    return os.lstat(current)
