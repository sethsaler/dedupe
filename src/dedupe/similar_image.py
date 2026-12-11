"""Perceptual near-duplicate detection for images and GIFs.

Uses global pHash/dHash for candidate finding, then regional, color and
fine-detail checks to reject "same scene, different moment" false positives.
Overlapping detail windows retain small expression/pose changes even when
compression or exposure changes add differences across the whole frame.

Memory-conscious: images are drafted/thumbnail-scaled before hashing so a
12MP phone photo never becomes a full-res RGB buffer in the worker pool.
"""

from __future__ import annotations

import hashlib
import io
import math
import os
import sys
import threading
import time
from bisect import bisect_right
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path

from .cache import CropHashBatch, DistinctReviews
from .grouping import cluster_around_best, verified_keeper_edges
from .image_frames import is_animated_image
from .models import FileRecord, MediaType
from .parallel import DEFAULT_IMAGE_WORKERS_CAP, map_parallel, stage_workers

ProgressCb = Callable[[str, int, int], None]

# Near-identical default (strict). Hamming distance on 64-bit pHash.
DEFAULT_THRESHOLD = 6

# Error-kind prefix; engine diagnostics classify on it.
ERROR_IMAGE_HASH_FAILED = "image hash failed"
# dHash is secondary; slightly looser than pHash.
DHASH_THRESHOLD = 10
# Regional tiles: same-image/different-res pairs score ~0–2; pose changes ~12–22.
# Require every region (4 quads + center) within this max Hamming distance.
DEFAULT_TILE_MAX = 8
# And average tile distance under this (catches spread-out pose diffs).
DEFAULT_TILE_MEAN = 5.0
# Dense detail check: grayscale thumbnails compared block by block. A pair is
# rejected only when one block differs a lot AND the difference is
# concentrated there (max/mean ratio high). Global resampling (recompression,
# rescaling, sub-degree rotation, exposure shifts) spreads small differences
# everywhere, so it passes; a burst-like local change spikes one block.
# Calibrated on tests/fixtures/astronaut.png: true re-exports score max ≤ 1.5
# at ratio ≤ 2, burst-like 60px shifts score max ≥ 4.9 at ratio ≥ 20.
DENSE_THUMB_SIZE = 128
DENSE_GRID = 8
DEFAULT_DENSE_LOCAL_MAX = 3.0
DEFAULT_DENSE_CONCENTRATION = 8.0
# Grayscale hashes ignore hue and largely ignore uniform brightness. Bound
# each color/alpha channel's mean absolute difference (0–255) as well: a loose
# 32-level allowance retains re-exports/moderate exposure edits, not different
# colors or substantially different transparency.
DEFAULT_DENSE_COLOR_MEAN_MAX = 32.0
# Channel means within this many levels of their average: a grayscale image.
MONOCHROME_BALANCE_MAX = 3.0
# A cached animation contains eight RGB thumbnails, up to 64 KB each in
# Pillow's storage; keep the worst-case thumbnail cache near 64 MB.
DENSE_CACHE_SIZE = 128
# Fine verification is lazy: only hash candidates decode these frames. The
# bounded grayscale cache stays light in RAM while avoiding cross-thread thrash.
DETAIL_MAX_SIDE = 768
DETAIL_CACHE_SIZE = 128

# pHash/dHash only need ~32×32 DCT input; anything larger is wasted decode/RAM.
# 512 keeps edge structure for rescaled/quality variants without loading full HEIC/JPEG.
HASH_MAX_SIDE = 512
# Normalize to this size before tiling so different resolutions compare fairly.
TILE_NORMALIZE = 256
# Only records without stored tile hashes reach the path cache; keep it large
# enough that a big scan never re-decodes the same file twice.
TILE_CACHE_SIZE = 65536
# Animation tiles retain ordered, time-aligned samples. Older first-frame-only
# tiles cannot verify animations and must be recomputed. t4: JPEGs are decoded
# at reduced size, which moves every hash of a file by a bit or two, so hashes
# from the full-size decode are computed again rather than compared with new ones.
TILE_HASH_VERSION = "t4"
# Formats whose decoder can produce a smaller image directly (JPEG's scaled
# inverse transform). The reduced image keeps both sides at or above
# HASH_MAX_SIDE, so the downscale that follows still only shrinks.
REDUCED_DECODE_FORMATS = frozenset({"JPEG", "MPO"})
ANIMATION_HASH_FRAMES = 8
MIN_ASPECT_RATIO_SIMILARITY = 0.95
# Rotated and mirrored copies (pixels turned by an app that ignored or dropped
# the EXIF orientation tag, or a mirrored front-camera export) share no global
# pHash with their source. Still images also store the pHash of each of the
# seven non-identity orientations so candidate lookup can find them; the pair
# is then verified with tiles and dense detail in the matched orientation, so
# the bar for "same photo" is unchanged. Order is fixed: the stored hashes are
# positional. Values are PIL Image.Transpose member names.
ORIENTATIONS = (
    "ROTATE_90",
    "ROTATE_180",
    "ROTATE_270",
    "FLIP_LEFT_RIGHT",
    "FLIP_TOP_BOTTOM",
    "TRANSPOSE",
    "TRANSVERSE",
)
# Orientations that swap width and height.
QUARTER_TURN_ORIENTATIONS = frozenset({"ROTATE_90", "ROTATE_270", "TRANSPOSE", "TRANSVERSE"})
ORIENTATION_HASH_VERSION = "o1"
CROP_HASH_VERSION = f"image-v1:{DETAIL_MAX_SIDE}:{ORIENTATION_HASH_VERSION}"
#: Stored in ``orientation_phashes`` on animations so cached scans do not
#: continuously backfill still-image turns (optionally followed by ``,<mid_phash>``).
ANIMATION_ORIENTATION_SENTINEL = f"{ORIENTATION_HASH_VERSION}:anim"
# EXIF Orientation tag and the values whose transpose swaps width and height.
EXIF_ORIENTATION = 0x0112
QUARTER_TURN_EXIF_ORIENTATIONS = frozenset({5, 6, 7, 8})
# Formats whose header orientation is verified to equal exif_transpose's
# (tests/test_similar_image.py); others take the decoding path.
HEADER_ORIENTATION_FORMATS = frozenset({"JPEG", "MPO", "PNG", "WEBP", "HEIF", "GIF"})
# Verification decodes a file once per scan at DETAIL_MAX_SIDE and derives
# every orientation, comparison size, tile, and dense thumbnail from it.
SAMPLE_CACHE_SIZE = 16
# A process pool sidesteps GIL contention in the pHash/dHash/tile math (small
# numpy/scipy ops hold the GIL even though Pillow's decoder releases it), but
# costs an interpreter spawn plus Pillow/imagehash imports per worker. Only
# batches at least this large amortize that startup; frozen macOS app bundles
# pay a higher spawn cost so they keep threads for larger batches.
PROCESS_POOL_MIN_IMAGES = 2048 if getattr(sys, "frozen", False) else 512
# Max candidate pairs packed into a single worker task so skewed hash buckets
# do not stall one straggler thread at 99%.
MAX_VERIFY_RUN_SIZE = 32
VERIFY_PROGRESS_MIN_INTERVAL = 0.1
JPEG_BITSTREAM_CHUNK_SIZE = 64 * 1024
CAPTURE_METADATA_CACHE_MAX = 65536
ICC_TRANSFORM_CACHE_SIZE = 64

_HEIF_LOCK = threading.Lock()
_HEIF_REGISTERED = False
_LAST_DENSE_FAILURE = threading.local()
_CAPTURE_METADATA_LOCK = threading.Lock()
_PREDECODED_LOCK = threading.Lock()
_PREDECODED_VERIFICATION_FRAMES: dict[tuple[str, int, int, int], tuple] = {}
IMAGE_PAIR_VERIFY_VERSION = "img-pair-v1"

_CAPTURE_METADATA_CACHE: dict[tuple[str, int, int, int], bool] = {}
_EXIF_TRANSPOSE_ORIENTATIONS = frozenset({2, 3, 4, 5, 6, 7, 8})
_ICC_PROBE_LEVELS = (0, 64, 128, 192, 255)


def ensure_heif_registered() -> None:
    """Register pillow-heif opener once, safely across worker threads."""
    global _HEIF_REGISTERED
    if _HEIF_REGISTERED:
        return
    with _HEIF_LOCK:
        if _HEIF_REGISTERED:
            return
        try:
            from pillow_heif import register_heif_opener

            register_heif_opener()
        except Exception:
            pass
        _HEIF_REGISTERED = True


_register_heif = ensure_heif_registered


def _has_alpha_channel(img) -> bool:
    return img.mode in ("RGBA", "LA", "PA") or (
        img.mode == "P" and "transparency" in getattr(img, "info", {})
    )


@lru_cache(maxsize=2)
def _icc_probe_image(mode: str):
    """5×5×5 RGB(A) color cube for detecting exact identity (sRGB) ICC transforms."""
    from PIL import Image as PILImage

    if mode == "RGBA":
        raw = bytes(
            c
            for r in _ICC_PROBE_LEVELS
            for g in _ICC_PROBE_LEVELS
            for b in _ICC_PROBE_LEVELS
            for c in (r, g, b, 255)
        )
    else:
        raw = bytes(
            c
            for r in _ICC_PROBE_LEVELS
            for g in _ICC_PROBE_LEVELS
            for b in _ICC_PROBE_LEVELS
            for c in (r, g, b)
        )
    return PILImage.frombytes(mode, (len(_ICC_PROBE_LEVELS) ** 3, 1), raw)


@lru_cache(maxsize=ICC_TRANSFORM_CACHE_SIZE)
def _icc_transform_cached(icc_bytes: bytes, mode: str) -> tuple[bool, object | None]:
    """Return ``(is_identity, compiled_transform)`` for ``(icc_bytes, mode)``.

    Standard sRGB profiles test identical on the 5×5×5 color cube and cache as
    ``(True, None)`` so subsequent images skip LittleCMS completely. Non-sRGB
    profiles (Display P3, Adobe RGB) reuse the compiled ``ImageCmsTransform``.
    """
    try:
        from PIL import ImageCms

        src_profile = ImageCms.ImageCmsProfile(io.BytesIO(icc_bytes))
        srgb_profile = ImageCms.createProfile("sRGB")
        xform = ImageCms.buildTransform(src_profile, srgb_profile, mode, mode)
        probe = _icc_probe_image(mode)
        if ImageCms.applyTransform(probe, xform).tobytes() == probe.tobytes():
            return True, None
        return False, xform
    except Exception:
        return True, None


def _convert_icc_to_srgb(frame, icc_bytes: bytes | None):
    if not icc_bytes:
        return frame
    mode = "RGBA" if frame.mode == "RGBA" else "RGB"
    is_identity, xform = _icc_transform_cached(bytes(icc_bytes), mode)
    if is_identity:
        return frame if frame.mode == mode else frame.convert(mode)
    try:
        from PIL import ImageCms

        converted = frame if frame.mode == mode else frame.convert(mode)
        return ImageCms.applyTransform(converted, xform)
    except Exception:
        return frame


def _thumbnail_size(width: int, height: int, max_side: int) -> tuple[int, int] | None:
    """Match Pillow's ``Image.thumbnail((max_side, max_side))`` target dimensions."""
    if width <= max_side and height <= max_side:
        return None
    aspect = width / height
    if 1.0 >= aspect:
        lo, hi = math.floor(max_side * aspect), math.ceil(max_side * aspect)
        new_w = max(min(lo, hi, key=lambda n: abs(aspect - n / max_side)), 1)
        return new_w, max_side
    lo, hi = math.floor(max_side / aspect), math.ceil(max_side / aspect)
    new_h = max(min(lo, hi, key=lambda n: 0 if n == 0 else abs(aspect - max_side / n)), 1)
    return max_side, new_h


def _composite_neutral_matte(frame):
    """Composite alpha onto neutral mid-gray (128, 128, 128) before hashing."""
    from PIL import Image as PILImage

    if frame.mode != "RGBA":
        return frame if frame.mode == "RGB" else frame.convert("RGB")
    canvas = PILImage.new("RGB", frame.size, (128, 128, 128))
    canvas.paste(frame, mask=frame.getchannel("A"))
    return canvas


def _downscale_for_hash(img, max_side: int = HASH_MAX_SIDE, *, preserve_alpha: bool = False):
    """Return ICC-normalized RGB(A) scaled so longest side <= max_side."""
    from PIL import Image as PILImage

    icc = getattr(img, "info", {}).get("icc_profile")
    has_alpha = _has_alpha_channel(img)
    target_mode = "RGBA" if (preserve_alpha or has_alpha) else "RGB"
    if img.mode == target_mode:
        target = _thumbnail_size(img.width, img.height, max_side)
        if target is not None:
            # Direct resize avoids an extra full-resolution copy before downscaling.
            frame = img.resize(target, PILImage.Resampling.BILINEAR, reducing_gap=2.0)
        else:
            # Detach from file-backed ImageFile so closing the source keeps frame valid.
            frame = img.copy()
    else:
        frame = img.convert(target_mode)
        if max(frame.size) > max_side:
            # Bilinear is enough pre-pHash and much cheaper than LANCZOS on 12MP shots.
            frame.thumbnail((max_side, max_side), PILImage.Resampling.BILINEAR)
    frame = _convert_icc_to_srgb(frame, icc)
    if preserve_alpha:
        return frame if frame.mode == "RGBA" else frame.convert("RGBA")
    if has_alpha or frame.mode == "RGBA":
        return _composite_neutral_matte(frame)
    return frame if frame.mode == "RGB" else frame.convert("RGB")


def probe_image_dimensions(path: str | Path) -> tuple[int | None, int | None]:
    """Read display-oriented image/GIF dimensions without computing hashes."""
    ensure_heif_registered()

    from PIL import Image, ImageOps

    with Image.open(path) as img:
        if is_animated_image(img):
            width, height = img.size
        elif img.format in HEADER_ORIENTATION_FORMATS:
            # The header and EXIF orientation give the size exif_transpose
            # would produce, without its full-resolution decode. (Pillow's
            # getexif() loads by itself where EXIF follows the pixels: PNG.)
            width, height = img.size
            if img.getexif().get(EXIF_ORIENTATION, 1) in QUARTER_TURN_EXIF_ORIENTATIONS:
                width, height = height, width
        else:
            # Elsewhere the orientation can depend on decoding (TIFF reads it
            # from tags at load), so match the hashing pass exactly.
            width, height = ImageOps.exif_transpose(img).size
        return int(width), int(height)


def _upright_hash_source(img, max_side: int = HASH_MAX_SIDE, *, exif=None, animated: bool | None = None):
    """``(upright image, display width, display height, animated)`` for hashing.

    The size is the file's own, read before any reduced decode. JPEGs are
    asked for a reduced decode first: turning the image loads it, and a
    request made after that has no effect.
    """
    from PIL import ImageOps

    if animated is None:
        animated = is_animated_image(img)
    width, height = img.size
    if animated:
        return img, width, height, True
    if img.format in REDUCED_DECODE_FORMATS:
        orient = (exif if exif is not None else img.getexif()).get(EXIF_ORIENTATION, 1)
        quarter_turn = orient in QUARTER_TURN_EXIF_ORIENTATIONS
        try:
            img.draft("RGB", (max_side, max_side))
        except Exception:
            pass
        if orient in _EXIF_TRANSPOSE_ORIENTATIONS:
            img = ImageOps.exif_transpose(img)
        if quarter_turn:
            width, height = height, width
    elif img.format in HEADER_ORIENTATION_FORMATS:
        orient = (exif if exif is not None else img.getexif()).get(EXIF_ORIENTATION, 1)
        if orient in _EXIF_TRANSPOSE_ORIENTATIONS:
            img = ImageOps.exif_transpose(img)
            width, height = img.size
        elif orient in QUARTER_TURN_EXIF_ORIENTATIONS:
            width, height = height, width
    else:
        img = ImageOps.exif_transpose(img)
        width, height = img.size
    return img, width, height, False


def compute_image_hashes(path: str | Path) -> tuple[str | None, str | None, int | None, int | None]:
    """Return (phash_hex, dhash_hex, width, height).

    Width/height are the *original* dimensions. Hashing works on a downscaled
    copy so large photos stay cheap in RAM/CPU.
    """
    phash, dhash, width, height, _tiles = compute_image_hashes_with_tiles(
        path, with_tiles=False
    )
    return phash, dhash, width, height


def compute_image_hashes_with_tiles(
    path: str | Path, *, with_tiles: bool = True
) -> tuple[str | None, str | None, int | None, int | None, tuple[str, ...] | None]:
    """Return (phash_hex, dhash_hex, width, height, tile_phashes).

    Regional tile hashes are derived from the frame decoded for pHash/dHash so
    verification never has to open the file a second time.
    """
    phash, dhash, width, height, tiles, _orientations = compute_image_fingerprint(
        path, with_tiles=with_tiles, with_orientations=False
    )
    return phash, dhash, width, height, tiles


@lru_cache(maxsize=1)
def _dct_tables():
    """Precomputed 8×32 unnormalized Type-II DCT basis and dihedral sign masks.

    Matches ``scipy.fftpack.dct(scipy.fftpack.dct(pixels, axis=0), axis=1)[:8, :8]``
    on 32×32 grayscale grids while deriving all 7 dihedral orientations directly
    from the single 8×8 low-frequency block with zero extra resizes or DCTs.
    Symmetrizing the halves and zeroing the AC row means prevents float64
    roundoff from flipping signs on flat/symmetric images.
    """
    import numpy as np

    n_half = np.arange(16, dtype=np.float64)
    k = np.arange(8, dtype=np.float64)[:, None]
    half = 2.0 * np.cos(np.pi * k * (2.0 * n_half + 1.0) / 64.0)
    basis = np.empty((8, 32), dtype=np.float64)
    basis[:, :16] = half
    for row in range(8):
        basis[row, 16:] = half[row, ::-1] if row % 2 == 0 else -half[row, ::-1]
    basis[1:] -= basis[1:].mean(axis=1, keepdims=True)
    basis_t = np.ascontiguousarray(basis.T)
    signs = np.array([1.0 if i % 2 == 0 else -1.0 for i in range(8)], dtype=np.float64)
    sign_row = signs[:, None]
    sign_col = signs[None, :]
    sign_both = sign_row * sign_col
    u64_be = np.dtype(">u8")
    return basis, basis_t, sign_row, sign_col, sign_both, u64_be


def _bits_to_hex64(bits) -> str:
    import numpy as np

    _b, _bt, _sr, _sc, _sb, u64_be = _dct_tables()
    val = int(np.packbits(bits).view(u64_be)[0])
    return f"{val:016x}"


def _phash_dct_block(grid32):
    import numpy as np

    basis, basis_t, _sr, _sc, _sb, _u64 = _dct_tables()
    pixels = np.asarray(grid32, dtype=np.float64)
    d8 = (basis @ pixels) @ basis_t
    d8[np.abs(d8) < 1e-9] = 0.0
    return d8


def _dct_block_to_hex(d8) -> str:
    import numpy as np

    return _bits_to_hex64((d8 > np.median(d8)).ravel())


def _resize_gray_32(gray_pil, gray_arr=None):
    """Downscale a grayscale frame to 32x32 for pHash (exact LANCZOS with reducing_gap=3.0)."""
    from PIL import Image as PILImage

    if gray_pil.size == (32, 32):
        return gray_pil
    return gray_pil.resize((32, 32), PILImage.Resampling.LANCZOS, reducing_gap=3.0)


def _dhash_hex_from_gray(gray) -> str:
    import numpy as np
    from PIL import Image as PILImage

    pixels = np.asarray(
        gray.resize((9, 8), PILImage.Resampling.LANCZOS, reducing_gap=3.0)
    )
    return _bits_to_hex64((pixels[:, 1:] > pixels[:, :-1]).ravel())


def _orientation_phashes_from_dct(d8) -> tuple[str, ...]:
    """Derive all 7 non-identity orientation pHashes from a single 8×8 DCT block."""
    _b, _bt, sign_row, sign_col, sign_both, _u64 = _dct_tables()
    dt = d8.T
    # Order matches ORIENTATIONS:
    # ROTATE_90, ROTATE_180, ROTATE_270, FLIP_LEFT_RIGHT, FLIP_TOP_BOTTOM, TRANSPOSE, TRANSVERSE
    return (
        _dct_block_to_hex(dt * sign_row),
        _dct_block_to_hex(d8 * sign_both),
        _dct_block_to_hex(dt * sign_col),
        _dct_block_to_hex(d8 * sign_col),
        _dct_block_to_hex(d8 * sign_row),
        _dct_block_to_hex(dt),
        _dct_block_to_hex(dt * sign_both),
    )


def _extract_capture_metadata(img, *, exif=None) -> bool:
    """Return True when ``img`` carries EXIF DateTimeOriginal + camera Make/Model."""
    try:
        exif_data = exif if exif is not None else img.getexif()
        capture = exif_data.get(36867)
        if not capture and exif_data.get(34665):
            capture = exif_data.get_ifd(34665).get(36867)
        return bool(capture and (exif_data.get(271) or exif_data.get(272)))
    except Exception:
        return False


def _store_capture_metadata(path: Path, has_meta: bool) -> None:
    key = _stat_key(str(path))
    if key is None:
        return
    with _CAPTURE_METADATA_LOCK:
        if len(_CAPTURE_METADATA_CACHE) >= CAPTURE_METADATA_CACHE_MAX:
            _CAPTURE_METADATA_CACHE.clear()
        _CAPTURE_METADATA_CACHE[key] = has_meta


def get_cached_capture_metadata(record: FileRecord) -> bool | None:
    """Look up EXIF capture-metadata flag captured during image hashing, if valid."""
    if (
        record.mtime_ns is not None
        and record.ctime_ns is not None
    ):
        key = (record.path, int(record.size), int(record.mtime_ns), int(record.ctime_ns))
    else:
        key = _stat_key(record.path)
        if key is None:
            return None
    with _CAPTURE_METADATA_LOCK:
        return _CAPTURE_METADATA_CACHE.get(key)


def _compute_image_fingerprint_full(
    path: str | Path,
    *,
    with_tiles: bool = True,
    with_orientations: bool = True,
    cache_capture_meta: bool = True,
) -> tuple[
    str | None,
    str | None,
    int | None,
    int | None,
    tuple[str, ...] | None,
    tuple[str, ...] | None,
    bool,
    str | None,
    bool,
]:
    ensure_heif_registered()

    from PIL import Image

    path = Path(path)
    with Image.open(path) as img:
        animated = is_animated_image(img)
        exif = None
        if animated:
            has_capture_meta = False
        else:
            try:
                exif = img.getexif()
            except Exception:
                exif = None
            has_capture_meta = _extract_capture_metadata(img, exif=exif)
        if cache_capture_meta:
            _store_capture_metadata(path, has_capture_meta)
        img, width, height, animated = _upright_hash_source(img, exif=exif, animated=animated)

        has_alpha_src = _has_alpha_channel(img)
        frames = _hash_frames(img, animated=animated)
        # Candidate lookup uses the first frame. Verification below preserves
        # frame order; XOR used to erase order and cancel repeated frame hashes.
        gray0 = frames[0].convert("L")
        d8_0 = _phash_dct_block(_resize_gray_32(gray0))
        phash = _dct_block_to_hex(d8_0)
        dhash = _dhash_hex_from_gray(gray0)
        if animated and len(frames) > 1:
            mid_gray = frames[len(frames) // 2].convert("L")
            mid_phash: str | None = _dct_block_to_hex(
                _phash_dct_block(_resize_gray_32(mid_gray))
            )
        else:
            mid_phash = None

        tiles: tuple[str, ...] | None = None
        if with_tiles:
            try:
                # Repeated playback samples may point to the same decoded GIF frame.
                tile_values = []
                previous = None
                for idx_f, frame in enumerate(frames):
                    if frame is not previous:
                        frame_tiles = _tile_phashes_from_image(
                            frame, gray_pil=gray0 if idx_f == 0 else None
                        )
                        previous = frame
                    tile_values.extend(frame_tiles)
                tiles = tuple(tile_values)
            except Exception:
                tiles = None

        orientations: tuple[str, ...] | None = None
        if with_orientations and not animated:
            orientations = _orientation_phashes_from_dct(d8_0)

        # If the image was not downscaled below DETAIL_MAX_SIDE and is opaque,
        # the decoded frames are already full verification quality — retain
        # them in the bounded pre-decode cache to avoid re-reading from disk.
        if (
            not has_alpha_src
            and width is not None
            and height is not None
            and max(width, height) <= HASH_MAX_SIDE
        ):
            skey = _stat_key(str(path))
            if skey is not None:
                with _PREDECODED_LOCK:
                    if len(_PREDECODED_VERIFICATION_FRAMES) < DETAIL_CACHE_SIZE:
                        _PREDECODED_VERIFICATION_FRAMES[skey] = (
                            tuple(frames),
                            None,
                            width,
                            height,
                            animated,
                        )

        return phash, dhash, width, height, tiles, orientations, animated, mid_phash, has_capture_meta


def compute_image_fingerprint(
    path: str | Path, *, with_tiles: bool = True, with_orientations: bool = True
) -> tuple[
    str | None, str | None, int | None, int | None, tuple[str, ...] | None, tuple[str, ...] | None
]:
    """Return (phash, dhash, width, height, tile_phashes, orientation_phashes).

    ``orientation_phashes`` holds the pHash of each ``ORIENTATIONS`` entry for
    still images, and is None for animations.
    """
    ph, dh, w, h, tiles, orientations, _animated, _mid, _has_meta = _compute_image_fingerprint_full(
        path, with_tiles=with_tiles, with_orientations=with_orientations
    )
    return ph, dh, w, h, tiles, orientations


def is_animation_orientation_sentinel(stored: str | None) -> bool:
    """Whether ``orientation_phashes`` marks a known animated image."""
    if not stored:
        return False
    return stored == ANIMATION_ORIENTATION_SENTINEL or stored.startswith(
        f"{ANIMATION_ORIENTATION_SENTINEL},"
    )


def decode_animation_midpoint_phash(stored: str | None) -> int | None:
    """Return stored midpoint pHash for an animated image if present."""
    prefix = f"{ANIMATION_ORIENTATION_SENTINEL},"
    if not stored or not stored.startswith(prefix):
        return None
    hex_hash = stored[len(prefix) :]
    try:
        return int(hex_hash, 16) if hex_hash else None
    except ValueError:
        return None


def _orientation_phashes(frame) -> tuple[str, ...]:
    """pHash of each non-identity orientation of a hashing frame.

    pHash reduces its input to a 32×32 grayscale grid before the DCT. All 7
    dihedral orientations follow directly from sign/transpose symmetries of the
    single 8×8 low-frequency DCT block.
    """
    from PIL import Image as PILImage

    grid = frame.convert("L").resize((32, 32), PILImage.Resampling.LANCZOS)
    return _orientation_phashes_from_dct(_phash_dct_block(grid))


def encode_orientation_phashes(values: tuple[str, ...]) -> str:
    return f"{ORIENTATION_HASH_VERSION}:" + ",".join(values)


def decode_orientation_phashes(stored: str | None) -> tuple[str, ...] | None:
    """Parse stored orientation hashes; anything else must be recomputed."""
    if not stored or not stored.startswith(f"{ORIENTATION_HASH_VERSION}:"):
        return None
    if is_animation_orientation_sentinel(stored):
        return None
    values = tuple(stored[len(ORIENTATION_HASH_VERSION) + 1 :].split(","))
    return values if len(values) == len(ORIENTATIONS) and all(values) else None


def _orient(img, orientation: str | None):
    if orientation is None:
        return img
    from PIL import Image as PILImage

    return img.transpose(PILImage.Transpose[orientation])


def _hash_frames(
    img,
    *,
    preserve_alpha: bool = False,
    max_side: int = HASH_MAX_SIDE,
    animated: bool | None = None,
) -> list:
    """Sample animations in playback order and time, independent of frame rate."""
    if animated is None:
        animated = is_animated_image(img)
    if not animated:
        return [_downscale_for_hash(img, max_side, preserve_alpha=preserve_alpha)]
    starts = []
    duration = 0.0
    for index in range(img.n_frames):
        img.seek(index)
        starts.append(duration)
        duration += max(10.0, float(img.info.get("duration", 100) or 100))
    frames = []
    previous = -1
    for sample in range(ANIMATION_HASH_FRAMES):
        timestamp = sample * (duration - 0.001) / (ANIMATION_HASH_FRAMES - 1)
        index = max(0, bisect_right(starts, timestamp) - 1)
        if index != previous:
            img.seek(index)
            frame = _downscale_for_hash(img, max_side, preserve_alpha=preserve_alpha)
            previous = index
        frames.append(frame)
    return frames


def _image_hash_job(
    path: str,
) -> tuple[
    str,
    str | None,
    str | None,
    int | None,
    int | None,
    tuple[str, ...] | None,
    tuple[str, ...] | str | None,
    bool | None,
    str | None,
]:
    """Worker: (path, phash, dhash, width, height, tile_phashes, orientation_phashes, has_capture_meta, error)."""
    try:
        (
            ph,
            dh,
            w,
            h,
            tiles,
            orientations,
            animated,
            mid_phash,
            has_capture_meta,
        ) = _compute_image_fingerprint_full(path, cache_capture_meta=False)
        encoded_orientations: tuple[str, ...] | str | None = orientations
        if animated:
            encoded_orientations = (
                f"{ANIMATION_ORIENTATION_SENTINEL},{mid_phash}"
                if mid_phash
                else ANIMATION_ORIENTATION_SENTINEL
            )
        return path, ph, dh, w, h, tiles, encoded_orientations, has_capture_meta, None
    except Exception as exc:
        return path, None, None, None, None, None, None, None, f"{ERROR_IMAGE_HASH_FAILED}: {exc}"


def _tile_phashes_from_image(
    img, comparison_side: int = TILE_NORMALIZE, *, gray_pil=None, gray_arr=None
) -> list[str]:
    """pHash of 4 quadrants + center crop after size normalization."""
    import numpy as np
    from PIL import Image as PILImage

    w = h = TILE_NORMALIZE
    g = gray_pil if gray_pil is not None else (img if img.mode == "L" else img.convert("L"))
    canvas = PILImage.new("L", (TILE_NORMALIZE, TILE_NORMALIZE), 0)
    target = _thumbnail_size(g.width, g.height, comparison_side)
    src_pil = (
        g.resize(target, PILImage.Resampling.BILINEAR, reducing_gap=2.0)
        if target is not None
        else g
    )
    ox = (TILE_NORMALIZE - src_pil.width) // 2
    oy = (TILE_NORMALIZE - src_pil.height) // 2
    canvas.paste(src_pil, (ox, oy))
    regions = (
        (0, 0, w // 2, h // 2),
        (w // 2, 0, w, h // 2),
        (0, h // 2, w // 2, h),
        (w // 2, h // 2, w, h),
        (w // 4, h // 4, w - w // 4, h - h // 4),  # center
    )
    basis, basis_t, _sr, _sc, _sb, _u64 = _dct_tables()
    batch = np.stack(
        [
            np.asarray(
                canvas.crop(box).resize(
                    (32, 32), PILImage.Resampling.LANCZOS, reducing_gap=2.0
                ),
                dtype=np.float64,
            )
            for box in regions
        ]
    )
    d8_batch = (basis @ batch) @ basis_t
    d8_batch[np.abs(d8_batch) < 1e-9] = 0.0
    return [_dct_block_to_hex(d8_batch[i]) for i in range(5)]

def _stat_key(path: str) -> tuple[str, int, int, int] | None:
    try:
        stat = Path(path).stat()
        return path, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
    except OSError:
        return None


def _crop_frame(frame, crop: tuple[int, int, int, int] | None, orig_w: int, orig_h: int):
    if crop is None or not orig_w or not orig_h:
        return frame
    left, top, right, bottom = crop
    fw, fh = frame.size
    sx, sy = fw / orig_w, fh / orig_h
    box = (
        max(0, min(fw - 1, round(left * sx))),
        max(0, min(fh - 1, round(top * sy))),
        max(1, min(fw, round(right * sx))),
        max(1, min(fh, round(bottom * sy))),
    )
    if box[2] <= box[0] or box[3] <= box[1]:
        return frame
    return frame.crop(box)


@lru_cache(maxsize=DETAIL_CACHE_SIZE)
def _verification_frames_cached(path: str, size: int, mtime_ns: int, ctime_ns: int):
    """Unified stat-keyed 768px decode cache: ``(rgb_frames, rgba_frames, orig_w, orig_h, animated)``.

    One decode per file serves tile pHashes, 128px dense/color checks, 768px
    fine-detail verification, and edited-copy alignment, and invalidates
    immediately on any file replacement (including preserved-size/mtime edits
    via ``ctime_ns``). For opaque images, ``rgba_frames`` is ``None`` so we
    avoid allocating full 768×768 RGBA buffers just to downscale to 128×128.
    """
    with _PREDECODED_LOCK:
        pre = _PREDECODED_VERIFICATION_FRAMES.get((path, size, mtime_ns, ctime_ns))
    if pre is not None:
        return pre
    ensure_heif_registered()
    from PIL import Image

    try:
        with Image.open(path) as img:
            img, width, height, animated = _upright_hash_source(img, max_side=DETAIL_MAX_SIDE)
            has_alpha = _has_alpha_channel(img)
            try:
                rgb = tuple(_hash_frames(img, max_side=DETAIL_MAX_SIDE, animated=animated))
            except Exception:
                rgb = None
            if has_alpha:
                try:
                    rgba = tuple(
                        _hash_frames(
                            img, preserve_alpha=True, max_side=DETAIL_MAX_SIDE, animated=animated
                        )
                    )
                except Exception:
                    rgba = None
            else:
                rgba = None
            return rgb, rgba, width, height, animated
    except Exception:
        return None, None, None, None, False


@lru_cache(maxsize=TILE_CACHE_SIZE)
def _tile_phashes_cached(
    path: str,
    size: int,
    mtime_ns: int,
    ctime_ns: int,
    comparison_side: int = TILE_NORMALIZE,
    orientation: str | None = None,
    crop: tuple[int, int, int, int] | None = None,
) -> tuple[str, ...] | None:
    frames, _rgba, orig_w, orig_h, _animated = _verification_frames_cached(
        path, size, mtime_ns, ctime_ns
    )
    if frames is None:
        return None
    try:
        tiles = [
            tile
            for frame in frames
            for tile in _tile_phashes_from_image(
                _orient(_crop_frame(frame, crop, orig_w, orig_h), orientation),
                comparison_side,
            )
        ]
        return tuple(tiles)
    except Exception:
        return None


def _tile_phashes_for_path(
    path: str,
    comparison_side: int = TILE_NORMALIZE,
    orientation: str | None = None,
    *,
    crop: tuple[int, int, int, int] | None = None,
) -> tuple[str, ...] | None:
    """Stat-keyed tile hashes for records without stored tiles or with orientations/crops."""
    key = _stat_key(path)
    if key is None:
        return None
    return _tile_phashes_cached(*key, comparison_side, orientation, crop)


def tile_distances(path_a: str, path_b: str) -> list[int] | None:
    """Per-tile Hamming distances between two images. None if either fails to load."""
    import imagehash

    ta = _tile_phashes_for_path(path_a)
    tb = _tile_phashes_for_path(path_b)
    if not ta or not tb or len(ta) != len(tb):
        return None
    return [
        int(imagehash.hex_to_hash(ta[i]) - imagehash.hex_to_hash(tb[i]))
        for i in range(len(ta))
    ]


def _tiles_agree(
    tiles_a: tuple[str, ...],
    tiles_b: tuple[str, ...],
    tile_max: int,
    tile_mean: float,
) -> bool:
    dists = [(int(a, 16) ^ int(b, 16)).bit_count() for a, b in zip(tiles_a, tiles_b, strict=True)]
    if max(dists) <= tile_max and (sum(dists) / len(dists)) <= tile_mean:
        return True
    # Symmetric +-1-frame temporal tolerance for animations (e.g. FPS-decimated GIFs).
    n_frames = len(tiles_a) // 5
    if n_frames <= 1 or len(tiles_a) % 5:
        return False

    def frame_ok(fa: tuple[str, ...], fb: tuple[str, ...]) -> bool:
        fd = [(int(a, 16) ^ int(b, 16)).bit_count() for a, b in zip(fa, fb, strict=True)]
        return max(fd) <= tile_max and (sum(fd) / 5.0) <= tile_mean

    frames_a = [tiles_a[i * 5 : (i + 1) * 5] for i in range(n_frames)]
    frames_b = [tiles_b[i * 5 : (i + 1) * 5] for i in range(n_frames)]
    for k in range(n_frames):
        lo, hi = max(0, k - 1), min(n_frames, k + 2)
        if not any(frame_ok(frames_a[k], frames_b[j]) for j in range(lo, hi)):
            return False
        if not any(frame_ok(frames_b[k], frames_a[j]) for j in range(lo, hi)):
            return False
    return True


def is_near_identical(
    path_a: str,
    path_b: str,
    *,
    tile_max: int = DEFAULT_TILE_MAX,
    tile_mean: float = DEFAULT_TILE_MEAN,
    tiles_a: tuple[str, ...] | None = None,
    tiles_b: tuple[str, ...] | None = None,
    dimensions_a: tuple[int | None, int | None] | None = None,
    dimensions_b: tuple[int | None, int | None] | None = None,
    orientation_a: str | None = None,
    crop_a: tuple[int, int, int, int] | None = None,
    crop_b: tuple[int, int, int, int] | None = None,
) -> bool:
    """
    True if regional structure matches (same image / scale / quality variants).
    False for same-person different-pose shots that can still pass global pHash.

    ``orientation_a`` compares path_a turned that way; stored ``tiles_a`` are
    for the file as decoded, so they are ignored for a turned or cropped comparison.
    """
    if orientation_a is not None or crop_a is not None:
        tiles_a = _tile_phashes_for_path(path_a, TILE_NORMALIZE, orientation_a, crop=crop_a)
    if crop_b is not None:
        tiles_b = _tile_phashes_for_path(path_b, TILE_NORMALIZE, None, crop=crop_b)
    if tiles_a is None:
        tiles_a = _tile_phashes_for_path(path_a)
    if tiles_b is None:
        tiles_b = _tile_phashes_for_path(path_b)
    if not tiles_a or not tiles_b or len(tiles_a) != len(tiles_b):
        # Missing evidence or a still/animation mismatch cannot establish similarity.
        return False
    try:
        dimensions_a = dimensions_a or probe_image_dimensions(path_a)
        dimensions_b = dimensions_b or probe_image_dimensions(path_b)
    except (OSError, ValueError):
        return False
    if crop_a is not None:
        dimensions_a = (crop_a[2] - crop_a[0], crop_a[3] - crop_a[1])
    if crop_b is not None:
        dimensions_b = (crop_b[2] - crop_b[0], crop_b[3] - crop_b[1])
    if all(dimensions_a) and all(dimensions_b):
        side_a = min(TILE_NORMALIZE, max(dimensions_a))
        side_b = min(TILE_NORMALIZE, max(dimensions_b))
        if side_a != side_b:
            # thumbnail never enlarges small downloads. Compare at the smaller
            # copy's scale so both hashes see the same content and padding.
            # Keep pair-specific hashes out of the persistent per-file cache.
            side = min(side_a, side_b)
            if side_a > side:
                tiles_a = _tile_phashes_for_path(path_a, side, orientation_a, crop=crop_a)
            if side_b > side:
                tiles_b = _tile_phashes_for_path(path_b, side, crop=crop_b)
            if not tiles_a or not tiles_b or len(tiles_a) != len(tiles_b):
                return False
    return _tiles_agree(tiles_a, tiles_b, tile_max, tile_mean)


@lru_cache(maxsize=DENSE_CACHE_SIZE)
def _dense_thumbs_cached(
    path: str,
    size: int,
    mtime_ns: int,
    ctime_ns: int,
    orientation: str | None = None,
    crop: tuple[int, int, int, int] | None = None,
):
    from PIL import Image

    if orientation is not None:
        upright = _dense_thumbs_cached(path, size, mtime_ns, ctime_ns, None, crop)
        return None if upright is None else tuple(_orient(frame, orientation) for frame in upright)
    rgb, rgba, orig_w, orig_h, _animated = _verification_frames_cached(
        path, size, mtime_ns, ctime_ns
    )
    frames = rgba if rgba is not None else rgb
    if frames is None:
        return None
    try:
        return tuple(
            _crop_frame(frame, crop, orig_w, orig_h).resize(
                (DENSE_THUMB_SIZE, DENSE_THUMB_SIZE), Image.Resampling.BILINEAR
            )
            for frame in frames
        )
    except Exception:
        return None


def _dense_thumbs_for_path(
    path: str,
    orientation: str | None = None,
    *,
    crop: tuple[int, int, int, int] | None = None,
):
    """Stat-keyed RGB/RGBA thumbnails for color and dense detail verification."""
    key = _stat_key(path)
    if key is None:
        return None
    return _dense_thumbs_cached(*key, orientation, crop)


def _block_means(diff) -> tuple[float, float]:
    height, width = diff.shape
    if (
        height >= DENSE_GRID
        and width >= DENSE_GRID
        and height % DENSE_GRID == 0
        and width % DENSE_GRID == 0
    ):
        bh = height // DENSE_GRID
        bw = width // DENSE_GRID
        means = diff.reshape(DENSE_GRID, bh, DENSE_GRID, bw).mean(axis=(1, 3))
        return float(means.mean()), float(means.max())
    rows = [j * height // DENSE_GRID for j in range(DENSE_GRID + 1)]
    cols = [i * width // DENSE_GRID for i in range(DENSE_GRID + 1)]
    means = [
        float(block.mean())
        for i in range(DENSE_GRID)
        for j in range(DENSE_GRID)
        if (block := diff[rows[j] : rows[j + 1], cols[i] : cols[i + 1]]).size
    ]
    if not means:
        return 0.0, 0.0
    return sum(means) / len(means), max(means)


def _dense_frame_difference(ta, tb) -> tuple[float, float]:
    """Mean and worst-block grayscale difference for one aligned frame pair."""
    import numpy as np

    diff = np.abs(
        np.asarray(ta.convert("L"), dtype=np.int16) - np.asarray(tb.convert("L"), dtype=np.int16)
    )
    return _block_means(diff)


def _dense_chroma_difference(ta, tb) -> tuple[float, float]:
    """Mean and worst-block Cb/Cr chroma difference for one aligned frame pair."""
    import numpy as np

    ya = np.asarray(ta.convert("YCbCr"), dtype=np.int16)[:, :, 1:]
    yb = np.asarray(tb.convert("YCbCr"), dtype=np.int16)[:, :, 1:]
    diff = np.abs(ya - yb).max(axis=2)
    return _block_means(diff)


@lru_cache(maxsize=DENSE_CACHE_SIZE)
def _dense_arrays_cached(
    path: str,
    size: int,
    mtime_ns: int,
    ctime_ns: int,
    orientation: str | None = None,
    crop: tuple[int, int, int, int] | None = None,
):
    """Precomputed ``(color_u8, gray_u8, cbcr_u8, has_alpha)`` per dense thumb frame."""
    import numpy as np

    thumbs = _dense_thumbs_cached(path, size, mtime_ns, ctime_ns, orientation, crop)
    if thumbs is None:
        return None
    out = []
    for t in thumbs:
        has_alpha = t.mode != "RGB"
        col = np.asarray(t if not has_alpha else (t if t.mode == "RGBA" else t.convert("RGBA")))
        gray = np.asarray(t.convert("L"))
        cbcr = np.asarray(t.convert("YCbCr"))[:, :, 1:]
        out.append((col, gray, cbcr, has_alpha))
    return tuple(out)


def _dense_arrays_for_path(
    path: str,
    orientation: str | None = None,
    *,
    crop: tuple[int, int, int, int] | None = None,
):
    key = _stat_key(path)
    if key is None:
        return None
    return _dense_arrays_cached(*key, orientation, crop)


@lru_cache(maxsize=DETAIL_CACHE_SIZE)
def _detail_frames_cached(
    path: str,
    size: int,
    mtime_ns: int,
    ctime_ns: int,
    crop: tuple[int, int, int, int] | None = None,
):
    rgb, _rgba, orig_w, orig_h, _animated = _verification_frames_cached(
        path, size, mtime_ns, ctime_ns
    )
    if rgb is None:
        return None
    return tuple(_crop_frame(frame, crop, orig_w, orig_h).convert("L") for frame in rgb)


@lru_cache(maxsize=DETAIL_CACHE_SIZE)
def _detail_blur_cached(
    path: str,
    size: int,
    mtime_ns: int,
    ctime_ns: int,
    crop: tuple[int, int, int, int] | None = None,
):
    """Precomputed ``(pil_frame, gray_u8, lazy_blur_slot)`` per detail frame.

    ``lazy_blur_slot`` holds ``[None]`` and is populated on demand only when the
    frame is used as the unmodified target side in ``aligned_detail_matches``,
    so a keeper compared against 71 siblings blurs once instead of 71 times
    while siblings that get tone-mapped never waste an unused blur.
    """
    import numpy as np

    frames = _detail_frames_cached(path, size, mtime_ns, ctime_ns, crop)
    if frames is None:
        return None
    return tuple((frame, np.asarray(frame), [None]) for frame in frames)


def _detail_frames_for_path(path: str, crop: tuple[int, int, int, int] | None = None):
    key = _stat_key(path)
    if key is None:
        return None
    return _detail_frames_cached(*key, crop)


def _detail_blur_for_path(path: str, crop: tuple[int, int, int, int] | None = None):
    key = _stat_key(path)
    if key is None:
        return None
    return _detail_blur_cached(*key, crop)


def _fine_detail_matches(
    path_a: str,
    path_b: str,
    orientation_a: str | None,
    *,
    crop_a: tuple[int, int, int, int] | None = None,
    crop_b: tuple[int, int, int, int] | None = None,
) -> bool:
    from PIL import Image

    from .image_detail import aligned_detail_matches

    left = _detail_blur_for_path(path_a, crop=crop_a)
    right = _detail_blur_for_path(path_b, crop=crop_b)
    if not left or not right or len(left) != len(right):
        return False

    def pair_matches(a_entry, b_entry) -> bool:
        a_frame, a_arr, a_blur = a_entry
        b_frame, b_arr, b_blur = b_entry
        if orientation_a is None:
            if a_frame.size == b_frame.size:
                return aligned_detail_matches(
                    a_arr, b_arr, _left_blur=a_blur, _right_blur=b_blur
                )
            a_turned = a_frame
            a_turned_blur = None
        else:
            a_turned = _orient(a_frame, orientation_a)
            a_turned_blur = None
        # Never invent detail by enlarging a small download. Both images get
        # the same sampling grid at the lower available resolution.
        size = min(a_turned.width, b_frame.width), min(a_turned.height, b_frame.height)
        if a_turned.size == size:
            a_cmp = a_arr if orientation_a is None else a_turned
            lb = a_blur if orientation_a is None else a_turned_blur
        else:
            a_cmp = a_turned.resize(size, Image.Resampling.LANCZOS)
            lb = None
        if b_frame.size == size:
            b_cmp = b_arr
            rb = b_blur
        else:
            b_cmp = b_frame.resize(size, Image.Resampling.LANCZOS)
            rb = None
        return aligned_detail_matches(a_cmp, b_cmp, _left_blur=lb, _right_blur=rb)

    if all(pair_matches(a, b) for a, b in zip(left, right, strict=True)):
        return True
    n_frames = len(left)
    if n_frames <= 1:
        return False
    # Symmetric +-1-frame temporal tolerance for animations (e.g. FPS-decimated GIFs).
    for k in range(n_frames):
        lo, hi = max(0, k - 1), min(n_frames, k + 2)
        if not any(pair_matches(left[k], right[j]) for j in range(lo, hi)):
            return False
        if not any(pair_matches(left[j], right[k]) for j in range(lo, hi)):
            return False
    return True


def dense_difference(
    path_a: str,
    path_b: str,
    *,
    orientation_a: str | None = None,
    crop_a: tuple[int, int, int, int] | None = None,
    crop_b: tuple[int, int, int, int] | None = None,
) -> tuple[float, float] | None:
    """Mean and worst-block mean abs difference of aligned grayscale samples.

    None if thumbnails fail to load or the still/animation sample counts differ.
    """
    frames_a = _dense_thumbs_for_path(path_a, orientation_a, crop=crop_a)
    frames_b = _dense_thumbs_for_path(path_b, crop=crop_b)
    if not frames_a or not frames_b or len(frames_a) != len(frames_b):
        return None
    differences = [
        _dense_frame_difference(ta, tb) for ta, tb in zip(frames_a, frames_b, strict=True)
    ]
    return (
        sum(mean for mean, _worst in differences) / len(differences),
        max(worst for _mean, worst in differences),
    )


def _absdiff_u8(a, b):
    from .image_detail import _get_cv2

    cv2 = _get_cv2()
    if cv2 is not None:
        return cv2.absdiff(a, b)
    import numpy as np

    return np.abs(a.astype(np.int16) - b.astype(np.int16))


def _dense_array_pair_ok(
    da,
    db,
    local_max: float,
    concentration: float,
    *,
    chroma_only_flag: list[bool] | None = None,
) -> bool:
    import numpy as np

    col_a, gray_a, cbcr_a, alpha_a = da
    col_b, gray_b, cbcr_b, alpha_b = db
    if not alpha_a and not alpha_b:
        color_diff = _absdiff_u8(col_a, col_b)
        if float(color_diff.reshape(-1, 3).mean(axis=0).max()) > DEFAULT_DENSE_COLOR_MEAN_MAX:
            return False
        has_alpha_pair = False
    else:
        if not alpha_a:
            a_rgba = np.empty((*col_a.shape[:2], 4), dtype=np.uint8)
            a_rgba[:, :, :3] = col_a
            a_rgba[:, :, 3] = 255
        else:
            a_rgba = col_a
        if not alpha_b:
            b_rgba = np.empty((*col_b.shape[:2], 4), dtype=np.uint8)
            b_rgba[:, :, :3] = col_b
            b_rgba[:, :, 3] = 255
        else:
            b_rgba = col_b
        color_diff = _absdiff_u8(a_rgba, b_rgba)
        if float(color_diff.reshape(-1, 4).mean(axis=0).max()) > DEFAULT_DENSE_COLOR_MEAN_MAX:
            return False
        has_alpha_pair = True
    mean, worst = _block_means(_absdiff_u8(gray_a, gray_b))
    if worst > local_max and mean > 0 and worst / mean > concentration:
        return False
    # Alpha-only edits can reveal/hide a local subject without changing RGB.
    if has_alpha_pair and np.any(color_diff[:, :, 3]):
        mean, worst = _block_means(color_diff[:, :, 3])
        if worst > local_max and mean > 0 and worst / mean > concentration:
            return False
    # Isoluminant local patches keep grayscale identical while shifting Cb/Cr.
    c_mean, c_worst = _block_means(_absdiff_u8(cbcr_a, cbcr_b).max(axis=2))
    chroma_limit = max(local_max * 2.0, 6.0)
    if c_worst > DEFAULT_DENSE_COLOR_MEAN_MAX * 2.0 or (
        c_worst > chroma_limit and c_mean > 0 and c_worst / c_mean > concentration
    ):
        if chroma_only_flag is not None:
            chroma_only_flag[0] = True
        return False
    return True


def _dense_frame_pair_ok(
    ta,
    tb,
    local_max: float,
    concentration: float,
    *,
    chroma_only_flag: list[bool] | None = None,
) -> bool:
    import numpy as np

    if ta.mode == "RGB" and tb.mode == "RGB":
        color_diff = np.abs(
            np.asarray(ta, dtype=np.int16) - np.asarray(tb, dtype=np.int16)
        )
        if float(color_diff.reshape(-1, 3).mean(axis=0).max()) > DEFAULT_DENSE_COLOR_MEAN_MAX:
            return False
        has_alpha_pair = False
    else:
        ta_rgba = ta if ta.mode == "RGBA" else ta.convert("RGBA")
        tb_rgba = tb if tb.mode == "RGBA" else tb.convert("RGBA")
        color_diff = np.abs(
            np.asarray(ta_rgba, dtype=np.int16) - np.asarray(tb_rgba, dtype=np.int16)
        )
        if float(color_diff.reshape(-1, 4).mean(axis=0).max()) > DEFAULT_DENSE_COLOR_MEAN_MAX:
            return False
        has_alpha_pair = True
    mean, worst = _dense_frame_difference(ta, tb)
    if worst > local_max and mean > 0 and worst / mean > concentration:
        return False
    # Alpha-only edits can reveal/hide a local subject without changing RGB.
    if has_alpha_pair and np.any(color_diff[:, :, 3]):
        mean, worst = _dense_frame_difference(ta_rgba.getchannel("A"), tb_rgba.getchannel("A"))
        if worst > local_max and mean > 0 and worst / mean > concentration:
            return False
    # Isoluminant local patches keep grayscale identical while shifting Cb/Cr.
    c_mean, c_worst = _dense_chroma_difference(ta, tb)
    chroma_limit = max(local_max * 2.0, 6.0)
    if c_worst > DEFAULT_DENSE_COLOR_MEAN_MAX * 2.0 or (
        c_worst > chroma_limit and c_mean > 0 and c_worst / c_mean > concentration
    ):
        if chroma_only_flag is not None:
            chroma_only_flag[0] = True
        return False
    return True

def is_dense_match(
    path_a: str,
    path_b: str,
    *,
    local_max: float = DEFAULT_DENSE_LOCAL_MAX,
    concentration: float = DEFAULT_DENSE_CONCENTRATION,
    orientation_a: str | None = None,
    crop_a: tuple[int, int, int, int] | None = None,
    crop_b: tuple[int, int, int, int] | None = None,
) -> bool:
    """Require similar colors/transparency and no concentrated local change.

    The local check rejects when the worst block exceeds local_max AND
    dominates the overall mean by concentration. The color check also rejects
    large, spread-out differences invisible to grayscale hashes. Missing
    thumbnails cannot verify a match, even when cached tile hashes agree.
    """
    _LAST_DENSE_FAILURE.aligned_local_reject = False
    frames_a = _dense_arrays_for_path(path_a, orientation_a, crop=crop_a)
    frames_b = _dense_arrays_for_path(path_b, crop=crop_b)
    if not frames_a or not frames_b or len(frames_a) != len(frames_b):
        return False

    def all_frames_ok() -> bool:
        chroma_flag = [False]
        if all(
            _dense_array_pair_ok(
                ta, tb, local_max, concentration, chroma_only_flag=chroma_flag
            )
            for ta, tb in zip(frames_a, frames_b, strict=True)
        ):
            return True
        n_frames = len(frames_a)
        if n_frames > 1:
            for k in range(n_frames):
                lo, hi = max(0, k - 1), min(n_frames, k + 2)
                if not any(
                    _dense_array_pair_ok(frames_a[k], frames_b[j], local_max, concentration)
                    for j in range(lo, hi)
                ):
                    return False
                if not any(
                    _dense_array_pair_ok(frames_a[j], frames_b[k], local_max, concentration)
                    for j in range(lo, hi)
                ):
                    return False
            return True
        if chroma_flag[0]:
            _LAST_DENSE_FAILURE.aligned_local_reject = True
        return False

    if not all_frames_ok():
        return False
    if _fine_detail_matches(path_a, path_b, orientation_a, crop_a=crop_a, crop_b=crop_b):
        return True
    _LAST_DENSE_FAILURE.aligned_local_reject = True
    return False


def _color_balance_agrees(
    path_a: str,
    path_b: str,
    *,
    crop_a: tuple[int, int, int, int] | None = None,
    crop_b: tuple[int, int, int, int] | None = None,
) -> bool:
    """Whole-image color balance, independent of crop and alignment.

    Feature alignment compares grayscale, so it cannot see a recolored
    subject. Each channel's mean is taken relative to the image's own overall
    mean, so exposure changes cancel. A monochrome side passes: black-and-white
    conversion is an edit of the same photo.
    """
    import numpy as np

    balances = []
    for path, crop in ((path_a, crop_a), (path_b, crop_b)):
        frames = _dense_thumbs_for_path(path, crop=crop)
        if not frames:
            return False
        means = np.asarray(frames[0], dtype=np.float32)[:, :, :3].reshape(-1, 3).mean(axis=0)
        balance = means - means.mean()
        if float(np.abs(balance).max()) < MONOCHROME_BALANCE_MAX:
            return True
        balances.append(balance)
    return float(np.abs(balances[0] - balances[1]).max()) <= DEFAULT_DENSE_COLOR_MEAN_MAX


def encode_tile_phashes(values: tuple[str, ...]) -> str:
    """Serialize tile hashes with the version that produced them."""
    return f"{TILE_HASH_VERSION}:" + ",".join(values)


def decode_tile_phashes(stored: str | None) -> tuple[str, ...] | None:
    """Parse stored tile hashes, ignoring values from an older tiling pipeline."""
    if not stored or not stored.startswith(f"{TILE_HASH_VERSION}:"):
        return None
    values = tuple(part for part in stored[len(TILE_HASH_VERSION) + 1 :].split(",") if part)
    return values or None


def _record_tile_phashes(record: FileRecord) -> tuple[str, ...] | None:
    """Load regional hashes once, retaining them on the record for the disk cache."""
    values = decode_tile_phashes(record.tile_phashes)
    if values:
        return values
    values = _tile_phashes_for_path(record.path)
    if values:
        record.tile_phashes = encode_tile_phashes(values)
    return values


def _compatible_aspect_ratios(
    a: FileRecord,
    b: FileRecord,
    orientation_a: str | None = None,
    *,
    crop_a: tuple[int, int, int, int] | None = None,
    crop_b: tuple[int, int, int, int] | None = None,
) -> bool:
    a_width = (crop_a[2] - crop_a[0]) if crop_a is not None else a.width
    a_height = (crop_a[3] - crop_a[1]) if crop_a is not None else a.height
    b_width = (crop_b[2] - crop_b[0]) if crop_b is not None else b.width
    b_height = (crop_b[3] - crop_b[1]) if crop_b is not None else b.height
    if not (a_width and a_height and b_width and b_height):
        return True
    if orientation_a in QUARTER_TURN_ORIENTATIONS:
        a_width, a_height = a_height, a_width
    left = a_width * b_height
    right = b_width * a_height
    return min(left, right) / max(left, right) >= MIN_ASPECT_RATIO_SIMILARITY


@lru_cache(maxsize=1)
def _mih_probe_masks():
    import numpy as np

    m0 = np.array([0], dtype=np.uint16)
    m1 = np.array([0] + [1 << b for b in range(16)], dtype=np.uint16)
    m2 = np.array(
        [0]
        + [1 << b for b in range(16)]
        + [(1 << i) | (1 << j) for i in range(16) for j in range(i + 1, 16)],
        dtype=np.uint16,
    )
    return m0, m1, m2


class HammingIndex:
    """All stored 64-bit hashes within a radius via 4x16-bit Multi-Index Hashing.

    Each 64-bit hash is indexed into four 16-bit CSR sub-tables. Using Norouzi's
    exact pigeonhole split with 0-, 1-, and 2-bit probes per sub-table keeps all
    radii up to 11 indexed (with O(1) slice lookups) instead of falling back to
    an O(N) full scan at r >= 8. Wider radii fall back to vectorized popcount.
    """

    MIH_CHUNKS = 4
    MIH_BITS = 16
    MAX_INDEXED_RADIUS = 11

    def __init__(self, hashes, radius: int) -> None:
        import numpy as np

        self._np = np
        self.keys = list(hashes)
        self.radius = radius
        self.values = np.array(self.keys, dtype=np.uint64)
        self._tables: list[tuple] = []
        if not self.keys:
            return
        for chunk_idx in range(self.MIH_CHUNKS):
            shift = np.uint64(chunk_idx * self.MIH_BITS)
            chunks = ((self.values >> shift) & np.uint64(0xFFFF)).astype(np.uint16)
            counts = np.bincount(chunks, minlength=65536)
            offsets = np.empty(65537, dtype=np.int32)
            offsets[0] = 0
            np.cumsum(counts, out=offsets[1:])
            order = np.argsort(chunks, kind="stable").astype(np.int32)
            self._tables.append((offsets, order))

    def _popcount(self, values):
        np = self._np
        if hasattr(np, "bitwise_count"):
            return np.bitwise_count(values)
        as_bytes = values.view(np.uint8).reshape(-1, 8)
        return np.unpackbits(as_bytes, axis=1).sum(axis=1)

    @staticmethod
    def _probe_plan(radius: int) -> list[tuple[int, int]]:
        q, rem = divmod(radius, 4)
        plan = []
        for chunk_idx in range(4):
            max_err = q if chunk_idx <= rem else q - 1
            if max_err >= 0:
                plan.append((chunk_idx, max_err))
        return plan

    def find(self, query: int, radius: int | None = None) -> list[tuple[int, int]]:
        """(distance, hash) for every stored hash within radius of query."""
        np = self._np
        radius = self.radius if radius is None else radius
        if not self.keys or radius < 0:
            return []
        if self._tables and radius <= self.MAX_INDEXED_RADIUS:
            masks = _mih_probe_masks()
            hits = []
            for chunk_idx, max_err in self._probe_plan(radius):
                offsets, order = self._tables[chunk_idx]
                chunk = (query >> (chunk_idx * self.MIH_BITS)) & 0xFFFF
                probes = (np.uint16(chunk) ^ masks[max_err]).astype(np.int32)
                starts = offsets[probes]
                ends = offsets[probes + 1]
                for start, end in zip(starts.tolist(), ends.tolist(), strict=True):
                    if end > start:
                        hits.append(order[start:end])
            if not hits:
                return []
            indexes = np.unique(np.concatenate(hits))
        else:
            indexes = np.arange(len(self.keys))
        distances = self._popcount(self.values[indexes] ^ np.uint64(query))
        near = np.flatnonzero(distances <= radius)
        return [(int(distances[i]), self.keys[int(indexes[i])]) for i in near]

    # Candidate pairs examined per batch of find_many: bounds its working
    # arrays to tens of megabytes however large the library is.
    BATCH_PAIRS = 1 << 21

    def find_many(self, queries, radius: int | None = None) -> list[tuple[int, int, object]]:
        """(query position, distance, hash) for every match of every query."""
        np = self._np
        radius = self.radius if radius is None else radius
        queries = np.asarray(queries, dtype=np.uint64)
        if not self.keys or not len(queries) or radius < 0:
            return []
        # A small arrivals index is cheaper to compare directly than to
        # generate dozens of 16-bit probes for each baseline orientation.
        indexed = (
            bool(self._tables) and radius <= self.MAX_INDEXED_RADIUS
            and (len(self.keys) > 32 or not hasattr(np, "bitwise_count"))
        )
        if indexed:
            masks = _mih_probe_masks()
            plan = self._probe_plan(radius)
            total_probes = sum(len(masks[err]) for _chunk, err in plan)
            per_query = max(1.0, total_probes * max(1.0, len(self.keys) / 65536.0))
        else:
            masks = None
            plan = []
            per_query = float(len(self.keys))
        step = max(1, int(self.BATCH_PAIRS // max(1.0, per_query)))
        found: list[tuple[int, int, object]] = []
        n_keys = len(self.keys)
        keys = self.keys
        for begin in range(0, len(queries), step):
            batch = queries[begin : begin + step]
            if indexed:
                matches = []
                assert masks is not None
                for chunk_idx, max_err in plan:
                    offsets, order = self._tables[chunk_idx]
                    probe_masks = masks[max_err]
                    chunks = ((batch >> np.uint64(chunk_idx * self.MIH_BITS)) & np.uint64(0xFFFF)).astype(
                        np.uint16
                    )
                    probed = (
                        chunks[:, None] ^ probe_masks[None, :]
                    ).astype(np.int32)
                    starts = offsets[probed]
                    sizes = offsets[probed + 1] - starts
                    hit_row, hit_probe = np.nonzero(sizes)
                    if not len(hit_row):
                        continue
                    hit_starts = starts[hit_row, hit_probe]
                    hit_sizes = sizes[hit_row, hit_probe]
                    ends = np.cumsum(hit_sizes)
                    within = np.arange(int(ends[-1]), dtype=np.int32) - np.repeat(
                        ends - hit_sizes, hit_sizes
                    )
                    row = np.repeat(hit_row, hit_sizes)
                    column = order[np.repeat(hit_starts, hit_sizes) + within]
                    near = self._popcount(self.values[column] ^ batch[row]) <= radius
                    if np.any(near):
                        matches.append(
                            row[near].astype(np.int64) * np.int64(n_keys) + column[near]
                        )
                if not matches:
                    continue
                pairs = np.unique(np.concatenate(matches))
                row, column = np.divmod(pairs, n_keys)
                distances = self._popcount(self.values[column] ^ batch[row])
            else:
                distances = self._popcount((batch[:, None] ^ self.values).ravel())
                distances = distances.reshape(len(batch), n_keys)
                row, column = np.nonzero(distances <= radius)
                distances = distances[row, column]
            found.extend(
                (begin + r, d, keys[c])
                for r, d, c in zip(
                    row.tolist(), distances.tolist(), column.tolist(), strict=True
                )
            )
        return found


_INVERSE_ORIENTATION = {
    "ROTATE_90": "ROTATE_270",
    "ROTATE_270": "ROTATE_90",
    "ROTATE_180": "ROTATE_180",
    "FLIP_LEFT_RIGHT": "FLIP_LEFT_RIGHT",
    "FLIP_TOP_BOTTOM": "FLIP_TOP_BOTTOM",
    "TRANSPOSE": "TRANSPOSE",
    "TRANSVERSE": "TRANSVERSE",
}


def _cropped_roi_hashes(
    path: str, crop: tuple[int, int, int, int]
) -> tuple[int, tuple[str, ...]] | None:
    """Compute cropped-ROI pHash and 7 turned pHashes from the unified 768px cache."""
    from PIL import Image as PILImage

    key = _stat_key(path)
    if key is None:
        return None
    rgb, _rgba, orig_w, orig_h, _animated = _verification_frames_cached(*key)
    if not rgb:
        return None
    roi = _crop_frame(rgb[0], crop, orig_w, orig_h)
    d8 = _phash_dct_block(roi.convert("L").resize((32, 32), PILImage.Resampling.LANCZOS))
    return int(_dct_block_to_hex(d8), 16), _orientation_phashes_from_dct(d8)


def _group_runs_by_first(
    items: list,
    key_fn: Callable,
    *,
    max_run_size: int = MAX_VERIFY_RUN_SIZE,
) -> list[list]:
    """Group consecutive items sharing ``key_fn`` into bounded chunks for work balance."""
    limit = max(1, int(max_run_size))
    runs: list[list] = []
    for item in items:
        key = key_fn(item)
        if runs and key_fn(runs[-1][0]) == key and len(runs[-1]) < limit:
            runs[-1].append(item)
        else:
            runs.append([item])
    return runs


def _is_byte_identical_pair(a: FileRecord, b: FileRecord) -> bool:
    """True when both records already carry matching non-empty SHA-256 & size."""
    return bool(
        a.size > 0
        and a.size == b.size
        and a.sha256
        and a.sha256 == b.sha256
        and a.media_type == b.media_type
    )


def find_similar_image_groups(
    records: list[FileRecord],
    *,
    threshold: int = DEFAULT_THRESHOLD,
    dhash_threshold: int = DHASH_THRESHOLD,
    tile_max: int = DEFAULT_TILE_MAX,
    tile_mean: float = DEFAULT_TILE_MEAN,
    dense_local_max: float = DEFAULT_DENSE_LOCAL_MAX,
    dense_concentration: float = DEFAULT_DENSE_CONCENTRATION,
    skip_paths: set[str] | None = None,
    distinct: DistinctReviews | None = None,
    progress: ProgressCb | None = None,
    workers: int | None = None,
    cancelled: Callable[[], bool] | None = None,
    pair_cache: tuple[dict, list] | None = None,
    crop_hashes: CropHashBatch | None = None,
    arrival_paths: set[str] | None = None,
) -> list[list[FileRecord]]:
    """
    Cluster near-identical images/GIFs.

    1. Global pHash via a 4x16-bit multi-index Hamming lookup (fast candidates),
       also with still rotated/mirrored pHashes, animation midpoint pHashes,
       and border-cropped ROI secondary pHashes when ``border_crop`` is set
    2. Secondary dHash + aspect-ratio filter
    3. Regional tile pHash (reject pose / composition changes)
    4. Dense, chroma, and fine detail checks (reject small local subject changes)
    """
    skip_paths = skip_paths or set()
    distinct = distinct or DistinctReviews.empty()
    n_workers = stage_workers(workers, cap=DEFAULT_IMAGE_WORKERS_CAP)
    media = [
        r
        for r in records
        if r.media_type in (MediaType.IMAGE, MediaType.GIF) and r.path not in skip_paths
    ]
    total = len(media)
    if total < 2:
        return []
    if arrival_paths is not None and not any(rec.path in arrival_paths for rec in media):
        # A video-only arrival cannot form an image pair. Do not decode or
        # hold verification frames for the entire image baseline.
        if progress:
            progress("image-cluster", total, total)
        return []

    # Compute hashes (parallel when uncached)
    need = []
    backfilling = set()
    for record in media:
        # Tiles carry the version of the decode that produced every hash of
        # the file. Discard obsolete hashes before trying the decode again.
        if not (record.phash and record.dhash and decode_tile_phashes(record.tile_phashes)):
            record.phash = record.dhash = record.tile_phashes = None
            record.orientation_phashes = None
            need.append(record)
        elif (
            record.media_type == MediaType.IMAGE
            and not is_animation_orientation_sentinel(record.orientation_phashes)
            and not decode_orientation_phashes(record.orientation_phashes)
        ):
            # Only the turns are missing. Keep upright hashes if backfill fails.
            backfilling.add(record.path)
            need.append(record)
    cached = total - len(need)
    if need:
        by_path = {r.path: r for r in need}

        def hash_progress(done: int, _total: int) -> None:
            if progress:
                progress("image-hash", cached + done, total)

        # Threads for small batches (I/O + Pillow C decode release the GIL
        # often enough, and there is no process-spawn cost); a process pool
        # once the uncached batch is large enough to amortize worker startup.
        backend = (
            "process"
            if n_workers > 1 and len(need) >= PROCESS_POOL_MIN_IMAGES
            else "thread"
        )
        # Chunk only for process pools to amortize IPC; threads pull 1 file at
        # a time so slow PNGs never bunch into a tail straggler chunk.
        hash_chunk = (
            min(16, max(1, len(need) // max(1, n_workers)))
            if backend == "process" and n_workers > 1
            else 1
        )
        results = map_parallel(
            _image_hash_job,
            [r.path for r in need],
            workers=n_workers,
            backend=backend,
            progress=hash_progress,
            progress_every=8,
            cancelled=cancelled,
            chunk_size=hash_chunk,
        )
        for path, ph, dh, w, h, tiles, orientations, has_capture_meta, err in results:
            rec = by_path[path]
            if err:
                if path not in backfilling:
                    rec.error = err
                continue
            rec.phash = ph
            rec.dhash = dh
            if tiles:
                rec.tile_phashes = encode_tile_phashes(tiles)
            if isinstance(orientations, str):
                rec.orientation_phashes = orientations
            elif orientations:
                rec.orientation_phashes = encode_orientation_phashes(orientations)
            if w:
                rec.width = w
            if h:
                rec.height = h
            if rec.capture_metadata is None:
                if has_capture_meta is not None:
                    rec.capture_metadata = has_capture_meta
                else:
                    cached_meta = get_cached_capture_metadata(rec)
                    if cached_meta is not None:
                        rec.capture_metadata = cached_meta

    if progress:
        progress("image-hash", total, total)

    hashed = [r for r in media if r.phash]
    if len(hashed) < 2:
        clear_image_comparison_cache()
        return []
    arrivals = None
    if arrival_paths is not None:
        arrivals = {i for i, rec in enumerate(hashed) if rec.path in arrival_paths}
        if not arrivals:
            clear_image_comparison_cache()
            if progress:
                progress("image-cluster", len(hashed), len(hashed))
            return []

    dhashes = {
        record.path: int(record.dhash, 16)
        for record in hashed
        if record.dhash
    }
    crop_rects: dict[str, tuple[int, int, int, int]] = {}
    crop_orientations: dict[int, tuple[int, ...]] = {}
    # Each pHash maps to (record_idx, is_cropped, is_midpoint)
    by_phash: dict[int, list[tuple[int, bool, bool]]] = {}
    crop_targets: list[tuple[int, str, tuple[int, int, int, int]]] = []
    for idx, record in enumerate(hashed):
        by_phash.setdefault(int(record.phash or "0", 16), []).append((idx, False, False))
        mid_phash = decode_animation_midpoint_phash(record.orientation_phashes)
        if mid_phash is not None:
            by_phash.setdefault(mid_phash, []).append((idx, False, True))
        if record.media_type == MediaType.IMAGE:
            box = record.comparison_crop
            if box is not None and (
                not (record.width and record.height)
                or (box.width, box.height) == (record.width, record.height)
            ):
                rect = (box.left, box.top, box.right, box.bottom)
                cached_crop = (
                    crop_hashes.get(record, CROP_HASH_VERSION, 1 + len(ORIENTATIONS))
                    if crop_hashes is not None else None
                )
                if cached_crop is None:
                    crop_targets.append((idx, record.path, rect))
                else:
                    crop_rects[record.path] = rect
                    crop_orientations[idx] = cached_crop[1:]
                    by_phash.setdefault(cached_crop[0], []).append((idx, True, False))

    if crop_targets:
        if cancelled and cancelled():
            raise InterruptedError("scan cancelled")

        def _crop_roi_job(
            item: tuple[int, str, tuple[int, int, int, int]],
        ) -> tuple[int, str, tuple[int, int, int, int], tuple[int, tuple[str, ...]] | None]:
            if cancelled and cancelled():
                raise InterruptedError("scan cancelled")
            idx, path, crop_rect = item
            return idx, path, crop_rect, _cropped_roi_hashes(path, crop_rect)

        def _crop_roi_progress(done: int, roi_total: int) -> None:
            if progress:
                progress("image-crop-hash", done, roi_total)

        roi_results = map_parallel(
            _crop_roi_job,
            crop_targets,
            workers=n_workers,
            backend="thread",
            progress=_crop_roi_progress,
            progress_every=4,
            cancelled=cancelled,
        )
        for idx, path, crop_rect, roi_hashes in roi_results:
            if roi_hashes is not None:
                crop_phash, crop_turns = roi_hashes
                crop_rects[path] = crop_rect
                crop_orientations[idx] = tuple(int(value, 16) for value in crop_turns)
                if crop_hashes is not None:
                    crop_hashes.put(
                        hashed[idx], CROP_HASH_VERSION, (crop_phash, *crop_orientations[idx])
                    )
                by_phash.setdefault(crop_phash, []).append((idx, True, False))

    tree = HammingIndex(by_phash, threshold)
    # Only expand pairs involving an arrival. Filtering after expansion
    # allocates every old-vs-old pair in common screenshot/hash buckets.
    queries = by_phash
    if arrivals is not None:
        queries = {}
        for key, entries in by_phash.items():
            for entry in entries:
                if entry[0] in arrivals:
                    queries.setdefault(key, []).append(entry)

    def verified_mode(
        rec: FileRecord,
        other: FileRecord,
        orientation: str | None,
        crop_a: tuple[int, int, int, int] | None,
        crop_b: tuple[int, int, int, int] | None,
        *,
        skip_dhash: bool = False,
    ) -> str:
        """Return ``matched``, ``detail_rejected``, or ``near_miss``."""
        if not _compatible_aspect_ratios(rec, other, orientation, crop_a=crop_a, crop_b=crop_b):
            return "near_miss"
        use_stored_tiles = orientation is None and crop_a is None and crop_b is None
        if use_stored_tiles:
            if (
                not skip_dhash
                and rec.path in dhashes
                and other.path in dhashes
                and (dhashes[rec.path] ^ dhashes[other.path]).bit_count() > dhash_threshold
            ):
                return "near_miss"
            tiles_a = _record_tile_phashes(rec)
            tiles_b = _record_tile_phashes(other)
            if not tiles_a or not tiles_b:
                return "near_miss"
        else:
            tiles_a = None
            tiles_b = _record_tile_phashes(other) if crop_b is None else None
        if not is_near_identical(
            rec.path,
            other.path,
            tile_max=tile_max,
            tile_mean=tile_mean,
            tiles_a=tiles_a,
            tiles_b=tiles_b,
            dimensions_a=(rec.width, rec.height),
            dimensions_b=(other.width, other.height),
            orientation_a=orientation,
            crop_a=crop_a,
            crop_b=crop_b,
        ):
            return "near_miss"
        _LAST_DENSE_FAILURE.aligned_local_reject = False
        if is_dense_match(
            rec.path,
            other.path,
            local_max=dense_local_max,
            concentration=dense_concentration,
            orientation_a=orientation,
            crop_a=crop_a,
            crop_b=crop_b,
        ):
            return "matched"
        if (
            orientation is None
            and crop_a is None
            and crop_b is None
            and getattr(_LAST_DENSE_FAILURE, "aligned_local_reject", False)
            and rec.path not in crop_rects
            and other.path not in crop_rects
        ):
            return "detail_rejected"
        return "near_miss"

    # Candidate lookup is index arithmetic; verification decodes both files.
    # Deduplicate (q_hash, matched_hash) pairs so symmetric edges are checked once.
    upright: dict[tuple[int, int], bool] = {}  # (i, j) -> skip_dhash
    cropped_upright: set[tuple[int, int]] = set()
    distinct_hashes = list(queries)
    for q_idx, _distance, matched_hash in tree.find_many(distinct_hashes, threshold):
        q_hash = distinct_hashes[q_idx]
        if arrivals is None and matched_hash < q_hash:
            continue
        left_entries = queries[q_hash]
        right_entries = by_phash[matched_hash]
        same_hash = q_hash == matched_hash
        for a_idx, a_crop, a_mid in left_entries:
            for b_idx, b_crop, b_mid in right_entries:
                if arrivals is None and same_hash and b_idx <= a_idx:
                    continue
                if a_idx == b_idx:
                    continue
                pair = (a_idx, b_idx) if a_idx < b_idx else (b_idx, a_idx)
                if a_crop or b_crop:
                    cropped_upright.add(pair)
                else:
                    skip_dh = a_mid or b_mid
                    upright[pair] = upright.get(pair, False) or skip_dh
    if cancelled and cancelled():
        raise InterruptedError("scan cancelled")

    turns: dict[tuple[int, int], list[tuple[int, str, bool]]] = {}

    def add_turns(sources, target_tree, targets):
        turned_queries: list[int] = []
        turned_source: list[tuple[int, int, bool]] = []
        for i in sources:
            record = hashed[i]
            if record.media_type != MediaType.IMAGE:
                continue
            turned = decode_orientation_phashes(record.orientation_phashes)
            if turned:
                for turn, value in enumerate(turned):
                    turned_queries.append(int(value, 16))
                    turned_source.append((i, turn, False))
            if i in crop_orientations:
                for turn, value in enumerate(crop_orientations[i]):
                    turned_queries.append(value)
                    turned_source.append((i, turn, True))
        for query, distance, matched_hash in target_tree.find_many(turned_queries, threshold):
            i, turn, i_crop = turned_source[query]
            orientation_name = ORIENTATIONS[turn]
            for j, j_crop, _j_mid in targets[matched_hash]:
                if j == i or hashed[j].media_type != MediaType.IMAGE:
                    continue
                if i < j:
                    turns.setdefault((i, j), []).append((distance, orientation_name, i_crop or j_crop))
                else:
                    inv = _INVERSE_ORIENTATION[orientation_name]
                    turns.setdefault((j, i), []).append((distance, inv, i_crop or j_crop))

    if arrivals is None:
        add_turns(range(len(hashed)), tree, by_phash)
    else:
        # The two oriented pHashes need not be exact inverses after rounding.
        # Preserve both lookup directions without probing old turns against old files.
        add_turns(arrivals, tree, by_phash)
        if len(arrivals) < len(hashed):
            old = (i for i in range(len(hashed)) if i not in arrivals)
            add_turns(old, HammingIndex(queries, threshold), queries)
    if cancelled and cancelled():
        raise InterruptedError("scan cancelled")

    jobs: dict[tuple[int, int], list[tuple[str | None, bool, bool]]] = {}
    all_pairs = sorted(upright.keys() | cropped_upright | turns.keys())
    for i, j in all_pairs:
        rec, other = hashed[i], hashed[j]
        if distinct and distinct.is_distinct(rec, other):
            continue
        # List of (orientation_name, use_crop, skip_dhash)
        modes: list[tuple[str | None, bool, bool]] = []
        seen_modes: set[tuple[str | None, bool]] = set()
        if (i, j) in upright:
            modes.append((None, False, upright[(i, j)]))
            seen_modes.add((None, False))
        if (i, j) in cropped_upright:
            modes.append((None, True, True))
            seen_modes.add((None, True))
        for _distance, orient_name, is_crop_mode in sorted(turns.get((i, j), ())):
            mode_key = (orient_name, is_crop_mode)
            if mode_key not in seen_modes:
                seen_modes.add(mode_key)
                modes.append((orient_name, is_crop_mode, True))
        jobs[i, j] = modes

    def verify_pair(pair) -> tuple[bool, bool]:
        i, j = pair
        rec, other = hashed[i], hashed[j]
        modes = jobs[pair]
        if _is_byte_identical_pair(rec, other):
            return True, False
        crop_a = crop_rects.get(rec.path)
        crop_b = crop_rects.get(other.path)
        near_miss = False
        detail_rejected = False
        for orientation, use_crop, skip_dh in modes:
            ca = crop_a if use_crop else None
            cb = crop_b if use_crop else None
            outcome = verified_mode(rec, other, orientation, ca, cb, skip_dhash=skip_dh)
            if outcome == "matched":
                return True, False
            if outcome == "detail_rejected":
                detail_rejected = True
            elif (
                (orientation is None or use_crop)
                and rec.media_type == MediaType.IMAGE
                and other.media_type == MediaType.IMAGE
            ):
                near_miss = True
        if detail_rejected and not near_miss and crop_a is None and crop_b is None:
            return False, False
        return False, near_miss

    cached_verdicts = pair_cache[0] if pair_cache is not None else None
    new_verdicts = pair_cache[1] if pair_cache is not None else None
    verdict_lock = threading.Lock()
    params_sig = (
        f"{IMAGE_PAIR_VERIFY_VERSION}|dh={dhash_threshold}|tm={tile_max}|"
        f"tmn={tile_mean:g}|dl={dense_local_max:g}|dc={dense_concentration:g}"
    )

    def _record_pair_sig(rec: FileRecord) -> str:
        cr = crop_rects.get(rec.path)
        cr_s = f"{cr[0]},{cr[1]},{cr[2]},{cr[3]}" if cr is not None else ""
        return f"{rec.size}:{rec.mtime_ns}:{rec.ctime_ns}:{rec.inode}:{cr_s}"

    def _pair_cache_lookup(pair: tuple[int, int]):
        if cached_verdicts is None:
            return None
        i, j = pair
        ra, rb = hashed[i], hashed[j]
        if ra.path <= rb.path:
            pk = (ra.path, rb.path)
            sa, sb = _record_pair_sig(ra), _record_pair_sig(rb)
            m_tag = ";".join(f"{o or ''},{int(uc)},{int(sd)}" for o, uc, sd in jobs[pair])
        else:
            pk = (rb.path, ra.path)
            sa, sb = _record_pair_sig(rb), _record_pair_sig(ra)
            m_tag = "R;" + ";".join(f"{o or ''},{int(uc)},{int(sd)}" for o, uc, sd in jobs[pair])
        full_params = f"{params_sig}|{m_tag}"
        hit = cached_verdicts.get(pk)
        if hit is not None and hit[0] == sa and hit[1] == sb and hit[2] == full_params:
            return hit[3]
        return (pk, sa, sb, full_params)

    def verify_run(run: list) -> list[tuple[int, int]]:
        from .edited_copy import verify_edited_copy

        matches = []
        pending_writes = []
        for pair in run:
            if cancelled and cancelled():
                raise InterruptedError("scan cancelled")
            lookup = _pair_cache_lookup(pair)
            if isinstance(lookup, bool):
                if lookup:
                    matches.append(pair)
                continue
            matched, near_miss = verify_pair(pair)
            if near_miss:
                a, b = (hashed[idx].path for idx in pair)
                ca, cb = crop_rects.get(a), crop_rects.get(b)
                matched = verify_edited_copy(a, b, crop_a=ca, crop_b=cb) and _color_balance_agrees(
                    a, b, crop_a=ca, crop_b=cb
                )
            if lookup is not None:
                pk, sa, sb, full_params = lookup
                pending_writes.append((pk[0], pk[1], sa, sb, full_params, int(bool(matched))))
            if matched:
                matches.append(pair)
        if pending_writes and new_verdicts is not None:
            with verdict_lock:
                new_verdicts.extend(pending_writes)
        return matches

    examined = 0
    last_emit = 0.0

    def verify_batch(pairs):
        nonlocal examined
        # Bound same-source chunks for reuse without serializing a whole keeper star.
        chunk = min(MAX_VERIFY_RUN_SIZE, max(1, len(pairs) // (4 * n_workers)))
        runs = _group_runs_by_first(pairs, lambda pair: pair[0], max_run_size=chunk)

        def report(done, total):
            nonlocal last_emit
            now = time.monotonic()
            if progress and (done in (1, total) or now - last_emit >= VERIFY_PROGRESS_MIN_INTERVAL):
                last_emit = now
                estimated = examined + len(pairs) * done // total
                pos = min(len(hashed) - 1, len(hashed) * estimated // len(jobs))
                progress("image-cluster", pos, len(hashed))

        results = map_parallel(
            verify_run, runs, workers=n_workers, backend="thread", progress=report,
            cancelled=cancelled,
        )
        examined += len(pairs)
        return (pair for run in results for pair in run)

    try:
        adjacency = verified_keeper_edges(
            hashed, jobs.keys(), verify_batch,
            exhaustive=arrivals is not None or bool(distinct), cancelled=cancelled,
        )
        if progress:
            progress("image-cluster", len(hashed), len(hashed))
    finally:
        # Records retain hashes for this run and the disk cache; free path cache.
        clear_image_comparison_cache()

    return cluster_around_best(hashed, adjacency, distinct, cancelled=cancelled)


def clear_image_comparison_cache() -> None:
    """Release comparison pixels and stat-keyed verification caches at a scan boundary."""
    _verification_frames_cached.cache_clear()
    _tile_phashes_cached.cache_clear()
    _dense_thumbs_cached.cache_clear()
    _dense_arrays_cached.cache_clear()
    _detail_frames_cached.cache_clear()
    _detail_blur_cached.cache_clear()
    with _PREDECODED_LOCK:
        _PREDECODED_VERIFICATION_FRAMES.clear()
    with _CAPTURE_METADATA_LOCK:
        _CAPTURE_METADATA_CACHE.clear()
    from .edited_copy import clear_edited_copy_cache

    clear_edited_copy_cache()


def _bruteforce_groups(
    hashed: list[FileRecord],
    threshold: int,
    dhash_threshold: int,
    tile_max: int,
    tile_mean: float,
    progress: ProgressCb | None = None,
    cancelled: Callable[[], bool] | None = None,
    distinct: DistinctReviews | None = None,
    dense_local_max: float = DEFAULT_DENSE_LOCAL_MAX,
    dense_concentration: float = DEFAULT_DENSE_CONCENTRATION,
) -> list[list[FileRecord]]:
    import imagehash

    distinct = distinct or DistinctReviews.empty()
    adjacency: dict[str, set[str]] = {record.path: set() for record in hashed}

    for i, a in enumerate(hashed):
        if cancelled and cancelled():
            raise InterruptedError("scan cancelled")
        ha = imagehash.hex_to_hash(a.phash)  # type: ignore[arg-type]
        for b in hashed[i + 1 :]:
            if distinct and distinct.is_distinct(a, b):
                continue
            if not _compatible_aspect_ratios(a, b):
                continue
            hb = imagehash.hex_to_hash(b.phash)  # type: ignore[arg-type]
            if (ha - hb) > threshold:
                continue
            if a.dhash and b.dhash and (
                imagehash.hex_to_hash(a.dhash) - imagehash.hex_to_hash(b.dhash)
            ) > dhash_threshold:
                continue
            if not is_near_identical(
                a.path, b.path, tile_max=tile_max, tile_mean=tile_mean,
                dimensions_a=(a.width, a.height),
                dimensions_b=(b.width, b.height),
            ):
                continue
            if not is_dense_match(
                a.path,
                b.path,
                local_max=dense_local_max,
                concentration=dense_concentration,
            ):
                continue
            adjacency[a.path].add(b.path)
            adjacency[b.path].add(a.path)
        if progress and (i + 1) % 20 == 0:
            progress("image-cluster", i + 1, len(hashed))

    clear_image_comparison_cache()

    return cluster_around_best(hashed, adjacency, distinct)


def jpeg_bitstream_sha256(
    path: str | Path,
    *,
    cancelled: Callable[[], bool] | None = None,
    chunk_size: int = JPEG_BITSTREAM_CHUNK_SIZE,
) -> str | None:
    """SHA-256 of JPEG image bitstream (SOI..EOI), skipping APP0..APP15/COM/post-EOI.

    Streams the file in chunks instead of loading the entire JPEG into RAM.
    Returns ``None`` for non-JPEG files, unreadable paths, or malformed streams.
    """
    step = max(16, int(chunk_size))
    try:
        with open(path, "rb") as stream:
            return _jpeg_bitstream_sha256_stream(stream, step=step, cancelled=cancelled)
    except InterruptedError:
        raise
    except OSError:
        return None


def _jpeg_bitstream_sha256_stream(
    stream,
    *,
    step: int,
    cancelled: Callable[[], bool] | None,
) -> str | None:
    file_size = os.fstat(stream.fileno()).st_size
    if file_size < 4:
        return None

    buf = b""
    pos = 0

    def check_cancel() -> None:
        if cancelled and cancelled():
            raise InterruptedError("scan cancelled")

    def refill() -> bool:
        nonlocal buf, pos
        check_cancel()
        chunk = stream.read(step)
        if not chunk:
            return False
        buf = chunk
        pos = 0
        return True

    def read_byte() -> int | None:
        nonlocal pos
        if pos >= len(buf) and not refill():
            return None
        val = buf[pos]
        pos += 1
        return val

    def read_exact(count: int) -> bytes | None:
        nonlocal buf, pos
        if count == 0:
            return b""
        avail = len(buf) - pos
        if avail >= count:
            out = buf[pos : pos + count]
            pos += count
            return out
        parts = [buf[pos:]] if avail else []
        need = count - avail
        buf = b""
        pos = 0
        while need > 0:
            check_cancel()
            chunk = stream.read(max(step, need))
            if not chunk:
                return None
            if len(chunk) >= need:
                parts.append(chunk[:need])
                buf = chunk[need:]
                pos = 0
                need = 0
            else:
                parts.append(chunk)
                need -= len(chunk)
        return b"".join(parts)

    def skip_bytes(count: int) -> bool:
        nonlocal buf, pos
        avail = len(buf) - pos
        if avail >= count:
            pos += count
            return True
        remaining = count - avail
        buf = b""
        pos = 0
        target = stream.tell() + remaining
        if target > file_size:
            return False
        stream.seek(target, os.SEEK_SET)
        return True

    def hash_bytes(hasher_obj, count: int) -> bool:
        nonlocal buf, pos
        remaining = count
        while remaining > 0:
            if pos >= len(buf) and not refill():
                return False
            take = min(remaining, len(buf) - pos)
            hasher_obj.update(buf[pos : pos + take])
            pos += take
            remaining -= take
        return True

    soi = read_exact(2)
    if soi != b"\xff\xd8":
        return None
    hasher = hashlib.sha256()
    hasher.update(b"\xff\xd8")
    saw_sos = False

    while True:
        check_cancel()
        lead = read_byte()
        if lead != 0xFF:
            return None
        marker = read_byte()
        while marker == 0xFF:
            marker = read_byte()
        if marker is None or marker in (0x00, 0xD8):
            return None
        if marker == 0xD9:  # EOI
            if not saw_sos:
                return None
            hasher.update(b"\xff\xd9")
            return hasher.hexdigest()
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:  # TEM or RST0..RST7
            hasher.update(bytes((0xFF, marker)))
            continue
        len_bytes = read_exact(2)
        if len_bytes is None:
            return None
        seg_len = int.from_bytes(len_bytes, "big")
        if seg_len < 2:
            return None
        payload_len = seg_len - 2
        if 0xE0 <= marker <= 0xEF or marker == 0xFE:  # APP0..APP15 or COM
            if not skip_bytes(payload_len):
                return None
            continue
        hasher.update(bytes((0xFF, marker)))
        hasher.update(len_bytes)
        if not hash_bytes(hasher, payload_len):
            return None
        if marker == 0xDA:  # SOS: scan entropy-coded data up to next marker
            saw_sos = True
            while True:
                if pos >= len(buf) and not refill():
                    return None
                # Fast scan across the entire current buffer without calling
                # hasher.update() on every 0xFF 0x00 byte-stuffed sequence.
                scan = pos
                buf_len = len(buf)
                hit_marker = False
                while True:
                    idx = buf.find(b"\xff", scan)
                    if idx == -1:
                        hasher.update(buf[pos:])
                        pos = buf_len
                        break
                    j = idx + 1
                    while j < buf_len and buf[j] == 0xFF:
                        j += 1
                    if j < buf_len:
                        nxt = buf[j]
                        if nxt == 0x00 or (0xD0 <= nxt <= 0xD7):
                            scan = j + 1
                            continue
                        # Found a non-RST marker inside this buffer.
                        if idx > pos:
                            hasher.update(buf[pos:idx])
                        buf = bytes((0xFF, nxt)) + buf[j + 1 :]
                        pos = 0
                        hit_marker = True
                        break
                    # Trailing 0xFF run at end of current buffer: flush up to idx and cross boundary.
                    if idx > pos:
                        hasher.update(buf[pos:idx])
                    ff_count = buf_len - idx
                    pos = buf_len
                    nxt = read_byte()
                    while nxt == 0xFF:
                        ff_count += 1
                        nxt = read_byte()
                    if nxt is None:
                        return None
                    if nxt == 0x00 or (0xD0 <= nxt <= 0xD7):
                        hasher.update(b"\xff" * ff_count + bytes((nxt,)))
                        scan = pos
                        continue
                    buf = bytes((0xFF, nxt)) + buf[pos:]
                    pos = 0
                    hit_marker = True
                    break
                if hit_marker:
                    break


def canonical_pixel_sha256(path: str | Path) -> str | None:
    """SHA-256 of canonical EXIF-transposed sRGB pixel bytes for still images."""
    ensure_heif_registered()
    try:
        from PIL import Image, ImageOps

        with Image.open(path) as img:
            if is_animated_image(img):
                return None
            icc = getattr(img, "info", {}).get("icc_profile")
            has_alpha = _has_alpha_channel(img)
            if img.format in HEADER_ORIENTATION_FORMATS:
                orient = img.getexif().get(EXIF_ORIENTATION, 1)
                upright = (
                    ImageOps.exif_transpose(img)
                    if orient in _EXIF_TRANSPOSE_ORIENTATIONS
                    else img
                )
            else:
                upright = ImageOps.exif_transpose(img)
            mode = "RGBA" if has_alpha else "RGB"
            converted = upright if upright.mode == mode else upright.convert(mode)
            converted = _convert_icc_to_srgb(converted, icc)
            if converted.mode == "RGBA":
                min_alpha, max_alpha = converted.getchannel("A").getextrema()
                if min_alpha == 255 and max_alpha == 255:
                    converted = converted.convert("RGB")
            header = f"{converted.mode}:{converted.width}x{converted.height}:".encode("ascii")
            hasher = hashlib.sha256()
            hasher.update(header)
            hasher.update(converted.tobytes())
            return hasher.hexdigest()
    except Exception:
        return None
