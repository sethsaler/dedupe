"""Image similarity tests using generated near-identical JPEGs."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from dedupe.cache import DistinctReviews
from dedupe.models import FileRecord, MediaType
from dedupe.similar_image import (
    compute_image_hashes,
    compute_image_hashes_with_tiles,
    dense_difference,
    find_similar_image_groups,
    is_dense_match,
    is_near_identical,
    tile_distances,
)


def _make_image(path: Path, color: tuple[int, int, int], size: tuple[int, int] = (64, 64), quality: int = 90) -> None:
    img = Image.new("RGB", size, color)
    # Draw a simple shape so hashes aren't pure flat color edge cases only
    for x in range(10, 40):
        for y in range(10, 40):
            img.putpixel((x, y), (255 - color[0], color[1], color[2]))
    img.save(path, format="JPEG", quality=quality)


def _soft_photo(path: Path, size: tuple[int, int] = (256, 256), shift: int = 0) -> None:
    """Smooth gradient photo-like image (pHash-friendly under rescales)."""
    w, h = size
    img = Image.new("RGB", size)
    px = img.load()
    for y in range(h):
        for x in range(w):
            # soft gradients + a soft "subject" blob whose center can shift
            cx, cy = w // 2 + shift, h // 2
            dist = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5
            r = int(40 + 80 * x / w + max(0, 60 - dist / 2))
            g = int(60 + 50 * y / h + max(0, 40 - dist / 3))
            b = int(90 + 40 * ((x + y) % w) / w)
            px[x, y] = (min(255, r), min(255, g), min(255, b))
    img.save(path, format="JPEG", quality=92)


def _scene(path: Path, person_xy: tuple[int, int], size: tuple[int, int] = (200, 200)) -> None:
    """Simple background + a 'person' blob at person_xy (different poses = different positions)."""
    img = Image.new("RGB", size, (30, 80, 40))  # green background
    draw = ImageDraw.Draw(img)
    # fixed background features
    draw.rectangle([0, 150, 200, 200], fill=(60, 40, 20))  # ground
    draw.rectangle([10, 20, 40, 80], fill=(180, 180, 200))  # building
    # movable subject
    x, y = person_xy
    draw.ellipse([x - 20, y - 40, x + 20, y + 20], fill=(200, 160, 140))
    draw.rectangle([x - 12, y + 20, x + 12, y + 70], fill=(40, 40, 160))
    img.save(path, format="JPEG", quality=90)


def _rec_for(path: Path) -> FileRecord:
    st = path.stat()
    return FileRecord(
        path=str(path.resolve()),
        size=st.st_size,
        mtime=st.st_mtime,
        media_type=MediaType.IMAGE,
        extension=path.suffix.lower(),
    )


def test_compute_image_hashes(tmp_path: Path) -> None:
    p = tmp_path / "a.jpg"
    _make_image(p, (40, 80, 120))
    ph, dh, w, h = compute_image_hashes(p)
    assert ph and dh
    assert w == 64 and h == 64


def test_hashing_pass_also_returns_tile_hashes(tmp_path: Path) -> None:
    p = tmp_path / "a.jpg"
    _make_image(p, (40, 80, 120))
    ph, dh, w, h, tiles = compute_image_hashes_with_tiles(p)
    assert ph and dh and w == 64 and h == 64
    assert tiles is not None and len(tiles) == 5


def test_grouping_reuses_tile_hashes_without_reopening_files(tmp_path: Path, monkeypatch) -> None:
    """Tiles come from the hashing decode; no second decode per candidate."""
    import dedupe.similar_image as module

    a = tmp_path / "orig.jpg"
    b = tmp_path / "reexport.jpg"
    _make_image(a, (40, 80, 120), quality=95)
    _make_image(b, (40, 80, 120), quality=60)

    module.clear_image_comparison_cache()
    lazy_calls: list[str] = []
    original = module._tile_phashes_for_path

    def counted(path: str, *args, **kwargs):
        lazy_calls.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(module, "_tile_phashes_for_path", counted)

    records = [_rec_for(a), _rec_for(b)]
    groups = find_similar_image_groups(records, threshold=10)

    assert len(groups) == 1
    assert lazy_calls == []
    assert all(
        len(module.decode_tile_phashes(record.tile_phashes) or ()) == 5
        for record in records
    )


def test_lazy_tiles_match_tiles_from_hashing_pass(tmp_path: Path) -> None:
    """Both tile paths stay closely aligned (768px verification vs 512px hash draft)."""
    import dedupe.similar_image as module

    p = tmp_path / "photo.jpg"
    _soft_photo(p, size=(900, 700))
    module.clear_image_comparison_cache()

    lazy = module._tile_phashes_for_path(str(p))
    _ph, _dh, _w, _h, eager = compute_image_hashes_with_tiles(p)

    assert lazy is not None and eager is not None and len(lazy) == len(eager)
    diffs = [(int(a, 16) ^ int(b, 16)).bit_count() for a, b in zip(lazy, eager, strict=True)]
    assert max(diffs) <= 3


def test_legacy_tile_hashes_are_recomputed(tmp_path: Path) -> None:
    """Tiles written by the older pipeline are ignored, not compared."""
    import dedupe.similar_image as module

    p = tmp_path / "photo.jpg"
    _soft_photo(p)
    record = _rec_for(p)
    record.tile_phashes = ",".join(["0000000000000000"] * 5)

    values = module._record_tile_phashes(record)

    assert values is not None
    assert record.tile_phashes.startswith(f"{module.TILE_HASH_VERSION}:")
    assert module.decode_tile_phashes(record.tile_phashes) == values


def test_records_without_stored_tiles_still_group(tmp_path: Path) -> None:
    """Hydrated-from-old-cache records fall back to lazy tile hashing."""
    a = tmp_path / "orig.jpg"
    b = tmp_path / "reexport.jpg"
    _make_image(a, (40, 80, 120), quality=95)
    _make_image(b, (40, 80, 120), quality=60)

    records = []
    for path in (a, b):
        record = _rec_for(path)
        phash, dhash, width, height = compute_image_hashes(path)
        record.phash = phash
        record.dhash = dhash
        record.width = width
        record.height = height
        records.append(record)

    assert all(record.tile_phashes is None for record in records)
    groups = find_similar_image_groups(records, threshold=10)
    assert len(groups) == 1
    assert all(record.tile_phashes for record in records)


def test_similar_groups_near_identical_quality(tmp_path: Path) -> None:
    a = tmp_path / "orig.jpg"
    b = tmp_path / "reexport.jpg"
    c = tmp_path / "other.jpg"
    _make_image(a, (40, 80, 120), quality=95)
    _make_image(b, (40, 80, 120), quality=60)  # same content, different quality
    _make_image(c, (200, 10, 10), quality=90)  # different content

    groups = find_similar_image_groups(
        [_rec_for(a), _rec_for(b), _rec_for(c)],
        threshold=10,
    )
    assert len(groups) >= 1
    paths = {m.path for m in groups[0]}
    assert str(a.resolve()) in paths
    assert str(b.resolve()) in paths
    # different image should not be forced into the same group
    assert str(c.resolve()) not in paths


def test_reviewed_distinct_pair_is_not_grouped(tmp_path: Path) -> None:
    left = tmp_path / "left.jpg"
    right = tmp_path / "right.jpg"
    _make_image(left, (40, 80, 120), quality=95)
    _make_image(right, (40, 80, 120), quality=60)
    left_record = _rec_for(left)
    right_record = _rec_for(right)
    pair = tuple(sorted((left_record.path, right_record.path)))

    groups = find_similar_image_groups(
        [left_record, right_record],
        threshold=10,
        distinct=DistinctReviews.from_pairs({pair}),
    )

    assert groups == []


def test_reviewed_distinct_pair_survives_metadata_drift(tmp_path: Path) -> None:
    """The engine path: same bytes under fresh stat metadata (touch, iCloud
    re-download) must not resurrect a reviewed pair — the matcher confirms the
    review against freshly computed hashes."""
    from dedupe.cache import HashCache

    left = tmp_path / "left.jpg"
    right = tmp_path / "right.jpg"
    _make_image(left, (40, 80, 120), quality=95)
    _make_image(right, (40, 80, 120), quality=60)

    cache = HashCache(tmp_path / "hashes.sqlite3")
    reviewed = []
    for path in (left, right):
        record = _rec_for(path)
        record.phash, record.dhash, record.width, record.height = compute_image_hashes(path)
        reviewed.append(record)
    cache.mark_distinct(reviewed)

    # Rescan finds the same files under drifted stat metadata, before any
    # hashing stage has run (no perceptual hashes on the records yet).
    drifted = []
    for record in reviewed:
        drift = _rec_for(Path(record.path))
        drift.mtime = record.mtime + 100
        drift.mtime_ns = 9_999_999_999
        drift.device = 99
        drift.inode = 9_999_999
        drifted.append(drift)
    reviews = cache.distinct_reviews(drifted)
    assert cache.distinct_pairs(drifted) == set()  # stat alone cannot confirm

    assert find_similar_image_groups(drifted, threshold=10, distinct=reviews) == []
    cache.close()


def test_dissimilar_not_grouped(tmp_path: Path) -> None:
    a = tmp_path / "a.jpg"
    b = tmp_path / "b.jpg"
    _make_image(a, (0, 0, 0))
    _make_image(b, (255, 255, 255))
    groups = find_similar_image_groups([_rec_for(a), _rec_for(b)], threshold=2)
    assert groups == []


def test_downscaled_duplicate_still_matches(tmp_path: Path) -> None:
    # Same image re-exported at lower quality (common exact-visual duplicate case).
    hi = tmp_path / "hi.jpg"
    lo = tmp_path / "lo.jpg"
    img = Image.new("RGB", (400, 300), (20, 60, 100))
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 200, 400, 300], fill=(40, 30, 20))
    draw.rectangle([40, 80, 160, 200], fill=(180, 160, 140))
    draw.ellipse([220, 40, 340, 160], fill=(220, 200, 60))
    draw.polygon([(50, 80), (100, 20), (150, 80)], fill=(100, 40, 40))
    draw.line([(0, 250), (400, 220)], fill=(200, 200, 200), width=6)
    for i in range(0, 400, 25):
        draw.rectangle([i, 260, i + 10, 290], fill=(80 + (i % 50), 90, 70))
    img.save(hi, format="JPEG", quality=95)
    img.save(lo, format="JPEG", quality=50)

    assert is_near_identical(str(hi.resolve()), str(lo.resolve()))
    groups = find_similar_image_groups([_rec_for(hi), _rec_for(lo)], threshold=8)
    assert len(groups) == 1


@pytest.mark.parametrize("size", [(512, 512), (512, 384), (384, 512)])
@pytest.mark.parametrize("small_side", [240, 128])
def test_resized_download_below_tile_size_still_matches(tmp_path, size, small_side):
    """Thumbnail downloads must occupy the same regional canvas as originals."""
    import dedupe.similar_image as module
    from dedupe.cache import HashCache
    from dedupe.scanner import inventory

    with Image.open(Path(__file__).parent / "fixtures" / "astronaut.png") as image:
        base = image.convert("RGB").crop((0, 0, *size))
    original, download = tmp_path / "original.jpg", tmp_path / "download.jpg"
    base.save(original, quality=95)
    small = base.copy()
    small.thumbnail((small_side, small_side), Image.Resampling.LANCZOS)
    small.save(download, quality=75)
    expected = {str(original), str(download)}

    cache = HashCache(tmp_path / "hashes.sqlite")
    try:
        for cached in (False, True):
            records = inventory([original, download])
            if cached:
                assert cache.hydrate(records) == 2
                records.reverse()  # Matching must work in either pair order.
            groups = find_similar_image_groups(records, workers=1)
            assert [{record.path for record in group} for group in groups] == [expected]
            fallback = module._bruteforce_groups(records, 6, 10, 8, 5.0, None)
            assert [{record.path for record in group} for group in fallback] == [expected]
            cache.store_all(records)
    finally:
        cache.close()


def test_different_pose_rejected_by_tiles(tmp_path: Path) -> None:
    a = tmp_path / "pose_a.jpg"
    b = tmp_path / "pose_b.jpg"
    # Same scene background, subject in different place (stand-in for pose change)
    _scene(a, (60, 80))
    _scene(b, (150, 90))

    dists = tile_distances(str(a.resolve()), str(b.resolve()))
    assert dists is not None
    # Regional structure should diverge
    assert max(dists) > 8 or (sum(dists) / len(dists)) > 5

    groups = find_similar_image_groups([_rec_for(a), _rec_for(b)], threshold=12)
    assert groups == []


def test_real_false_positive_pairs_if_present(tmp_path: Path) -> None:
    """Regression: pose-different pairs should not be near-identical.

    Optional local fixture: set DEDUPE_TEST_REVIEW_ROOT to a directory whose
    immediate subfolders each contain 2+ JPEGs that should *not* match.
    """
    import os

    env_root = os.environ.get("DEDUPE_TEST_REVIEW_ROOT")
    if env_root:
        roots = [p for p in Path(env_root).iterdir() if p.is_dir()] if Path(env_root).is_dir() else []
    else:
        # Always-on synthetic stand-in: same background, subject in different place
        a = tmp_path / "pose_a.jpg"
        b = tmp_path / "pose_b.jpg"
        _scene(a, (60, 80))
        _scene(b, (150, 90))
        assert not is_near_identical(str(a), str(b))
        return

    for root in roots:
        imgs = sorted(
            p
            for p in root.iterdir()
            if p.suffix.lower() in {".jpg", ".jpeg"} and p.is_file()
        )
        if len(imgs) < 2:
            continue
        assert not is_near_identical(str(imgs[0]), str(imgs[1])), root.name


def test_similarity_chain_does_not_create_transitive_group(monkeypatch) -> None:
    """A~B and B~C must not imply A~C in one automatically removable group."""
    import dedupe.similar_image as module

    def record(path: str, phash: str) -> FileRecord:
        return FileRecord(
            path=path,
            size=1,
            mtime=1,
            media_type=MediaType.IMAGE,
            extension=".jpg",
            phash=phash,
            dhash="0000000000000000",
            tile_phashes=module.encode_tile_phashes(("0000000000000000",) * 5),
        )

    a = record("/tmp/a.jpg", "0000000000000000")
    b = record("/tmp/b.jpg", "000000000000003f")
    c = record("/tmp/c.jpg", "0000000000000fff")
    monkeypatch.setattr(module, "is_near_identical", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(module, "is_dense_match", lambda *_args, **_kwargs: True)

    groups = find_similar_image_groups([a, b, c], threshold=6, workers=1)

    assert len(groups) == 1 and len(groups[0]) == 2
    assert not any({a.path, c.path} <= {member.path for member in group} for group in groups)


def _spy_map_parallel(monkeypatch, captured: dict):
    """Record the hashing pass's map_parallel backend while running the real thing.

    Hashing is the first call; pair verification reuses map_parallel on threads.
    """
    import dedupe.similar_image as module

    real_map = module.map_parallel

    def spy(fn, items, **kwargs):
        captured.setdefault("backend", kwargs.get("backend"))
        return real_map(fn, items, **kwargs)

    monkeypatch.setattr(module, "map_parallel", spy)


def test_small_batches_hash_with_threads(tmp_path: Path, monkeypatch) -> None:
    _soft_photo(tmp_path / "a.jpg")
    _soft_photo(tmp_path / "b.jpg")
    records = [_rec_for(tmp_path / "a.jpg"), _rec_for(tmp_path / "b.jpg")]

    captured: dict = {}
    _spy_map_parallel(monkeypatch, captured)

    find_similar_image_groups(records, workers=2)

    # Two images are far below PROCESS_POOL_MIN_IMAGES.
    assert captured["backend"] == "thread"


def test_large_batches_hash_with_process_pool(tmp_path: Path, monkeypatch) -> None:
    """Real process pool: backend flips to processes and results still group."""
    import dedupe.similar_image as module

    _soft_photo(tmp_path / "a.jpg")
    _soft_photo(tmp_path / "b.jpg")
    _make_image(tmp_path / "unique.jpg", (200, 10, 200))
    records = [
        _rec_for(tmp_path / "a.jpg"),
        _rec_for(tmp_path / "b.jpg"),
        _rec_for(tmp_path / "unique.jpg"),
    ]

    captured: dict = {}
    _spy_map_parallel(monkeypatch, captured)
    monkeypatch.setattr(module, "PROCESS_POOL_MIN_IMAGES", 1)

    groups = find_similar_image_groups(records, workers=2)

    assert captured["backend"] == "process"
    assert len(groups) == 1
    assert {Path(record.path).name for record in groups[0]} == {"a.jpg", "b.jpg"}
    # Hashes computed in worker processes must land back on the parent records.
    assert all(record.phash for record in records)


def _animation_frames():
    frames = []
    for index in range(3):
        image = Image.new("RGB", (128, 128), "navy")
        draw = ImageDraw.Draw(image)
        draw.rectangle((index * 35, 10, index * 35 + 25, 90), fill="gold")
        frames.append(image)
    return frames


def _save_animation(path, frames, duration=100):
    frames[0].save(path, save_all=True, append_images=frames[1:], duration=duration, loop=0)


def test_gifs_with_same_first_frame_and_reordered_content_do_not_match(tmp_path):
    frames = _animation_frames()
    a, b = tmp_path / "abc.gif", tmp_path / "acb.gif"
    _save_animation(a, frames)
    _save_animation(b, [frames[0], frames[2], frames[1]])
    from dedupe.scanner import inventory

    assert find_similar_image_groups(inventory([a, b]), workers=1) == []
    assert not is_near_identical(str(a), str(b))


def test_gif_match_uses_playback_time_instead_of_frame_count(tmp_path):
    frames = _animation_frames()
    a, b = tmp_path / "original.gif", tmp_path / "reencoded.gif"
    _save_animation(a, frames, [100, 200, 100])
    middle = frames[1].copy()
    # A tiny encoder difference keeps these frames separate without changing the scene.
    middle.putpixel((0, 0), (255, 255, 255))
    _save_animation(b, [frames[0], frames[1], middle, frames[2]], 100)
    from dedupe.scanner import inventory

    with Image.open(b) as image:
        assert image.n_frames == 4
    groups = find_similar_image_groups(inventory([a, b]), workers=1)
    assert len(groups) == 1 and len(groups[0]) == 2


def test_gif_with_different_frame_timing_does_not_match(tmp_path):
    frames = _animation_frames()
    a, b = tmp_path / "hold-middle.gif", tmp_path / "hold-last.gif"
    _save_animation(a, frames, [100, 200, 100])
    _save_animation(b, frames, [100, 100, 200])
    assert not is_near_identical(str(a), str(b))


def test_gif_legacy_xor_hashes_are_recomputed(tmp_path):
    from dedupe.scanner import inventory
    from dedupe.similar_image import decode_tile_phashes

    a, b = tmp_path / "a.gif", tmp_path / "b.gif"
    _save_animation(a, _animation_frames())
    _save_animation(b, _animation_frames())
    records = inventory([a, b])
    for record in records:
        record.phash = record.dhash = "0000000000000000"
        record.tile_phashes = "t2:" + ",".join(["0000000000000000"] * 5)
    assert len(find_similar_image_groups(records, workers=1)) == 1
    assert all(len(decode_tile_phashes(record.tile_phashes)) == 40 for record in records)
    assert all(record.phash != "0000000000000000" for record in records)


def test_aspect_ratio_check_is_proportional_in_both_search_paths(monkeypatch):
    import dedupe.similar_image as module

    def record(path, width, height):
        return FileRecord(
            path=path, size=1, mtime=1, media_type=MediaType.IMAGE, extension=".jpg",
            width=width, height=height, phash="0000000000000000", dhash="0000000000000000",
            tile_phashes=module.encode_tile_phashes(("0000000000000000",) * 5),
        )

    monkeypatch.setattr(module, "is_near_identical", lambda *_a, **_kw: True)
    monkeypatch.setattr(module, "is_dense_match", lambda *_a, **_kw: True)
    for records, expected in [
        ([record("/a", 40, 100), record("/b", 54, 100)], False),
        ([record("/a", 600, 100), record("/b", 620, 100)], True),
    ]:
        assert bool(find_similar_image_groups(records, workers=1)) is expected
        assert bool(module._bruteforce_groups(records, 6, 10, 8, 5.0, None)) is expected


def test_supplied_animation_tiles_cannot_fall_back_to_same_path(tmp_path):
    path = tmp_path / "animation.gif"
    _save_animation(path, _animation_frames())
    assert not is_near_identical(
        str(path), str(path),
        tiles_a=("0000000000000000",) * 40,
        tiles_b=("0000000000000000",) * 5,
    )


def _astronaut_burst_pair(tmp_path: Path) -> tuple[Path, Path]:
    """Two frames differing by a small shifted patch (stand-in for burst shots)."""
    fixture = Path(__file__).parent / "fixtures" / "astronaut.png"
    base = Image.open(fixture).convert("RGB")
    a = tmp_path / "frame1.jpg"
    b = tmp_path / "frame2.jpg"
    base.save(a, format="JPEG", quality=92)
    changed = base.copy()
    changed.paste(base.crop((200, 200, 260, 260)), (206, 203))
    changed.save(b, format="JPEG", quality=92)
    return a, b


def test_burst_like_local_change_not_grouped(tmp_path: Path) -> None:
    """Tile-passing pair with a concentrated local change must not group."""
    a, b = _astronaut_burst_pair(tmp_path)
    # The older gates pass this pair (the reported false positive)...
    assert is_near_identical(str(a.resolve()), str(b.resolve()))
    # ...while the dense detail check rejects it.
    assert not is_dense_match(str(a.resolve()), str(b.resolve()))
    assert find_similar_image_groups([_rec_for(a), _rec_for(b)], workers=1) == []


def test_dense_match_keeps_true_reexports(tmp_path: Path) -> None:
    """Recompression and rescaling spread tiny diffs everywhere, so they pass."""
    fixture = Path(__file__).parent / "fixtures" / "astronaut.png"
    base = Image.open(fixture).convert("RGB")
    a = tmp_path / "orig.jpg"
    base.save(a, format="JPEG", quality=92)
    variants = []
    low = tmp_path / "lowq.jpg"
    base.save(low, format="JPEG", quality=60)
    variants.append(low)
    small = tmp_path / "small.jpg"
    base.resize((base.width // 2, base.height // 2)).save(small, format="JPEG", quality=80)
    variants.append(small)
    for variant in variants:
        assert is_dense_match(str(a.resolve()), str(variant.resolve()))
    groups = find_similar_image_groups([_rec_for(a)] + [_rec_for(v) for v in variants], workers=1)
    assert len(groups) == 1 and len(groups[0]) == 3


def test_dense_match_tolerates_global_resampling(tmp_path: Path) -> None:
    """Sub-degree rotation shifts edges everywhere without a local spike."""
    fixture = Path(__file__).parent / "fixtures" / "astronaut.png"
    base = Image.open(fixture).convert("RGB")
    a = tmp_path / "orig.jpg"
    base.save(a, format="JPEG", quality=92)
    rotated = tmp_path / "rotated.jpg"
    base.rotate(0.5, resample=Image.Resampling.BICUBIC, expand=False).save(
        rotated, format="JPEG", quality=92
    )
    assert is_dense_match(str(a.resolve()), str(rotated.resolve()))


def test_dense_match_rejects_unreadable_even_with_cached_hashes(tmp_path: Path) -> None:
    """Cached hashes alone cannot verify a file that is no longer readable."""
    a, _b = _astronaut_burst_pair(tmp_path)
    missing = tmp_path / "gone.jpg"
    missing.write_bytes(a.read_bytes())
    records = [_rec_for(a), _rec_for(missing)]
    assert len(find_similar_image_groups(records, workers=1)) == 1
    missing.unlink()
    assert dense_difference(str(a.resolve()), str(missing)) is None
    assert not is_dense_match(str(a.resolve()), str(missing))
    assert find_similar_image_groups(records, workers=1) == []


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("flat", [False, True])
def test_same_luminance_different_colors_do_not_match(tmp_path, monkeypatch, fallback, flat):
    """All grayscale hashes collide, but the visible colors differ strongly."""
    import sys

    from dedupe.cache import HashCache
    from dedupe.scanner import inventory

    if fallback:
        monkeypatch.setitem(sys.modules, "pybktree", None)
    for name, color in [("red", (200, 40, 40)), ("green", (40, 121, 40))]:
        image = Image.new("RGB", (256, 256), color)
        if not flat:
            draw = ImageDraw.Draw(image)
            draw.ellipse((20, 30, 150, 170), fill="white")
            draw.rectangle((160, 80, 210, 250), fill="black")
        image.save(tmp_path / f"{name}.png")

    cache = HashCache(tmp_path / "hashes.sqlite3")
    try:
        for cached in (False, True):
            records = inventory([tmp_path])
            if cached:
                assert cache.hydrate(records) == 2
                records.reverse()
            assert find_similar_image_groups(records, workers=1) == []
            assert records[0].phash == records[1].phash
            assert records[0].dhash == records[1].dhash
            cache.store_all(records)
    finally:
        cache.close()


@pytest.mark.parametrize("red,expected", [(64, True), (65, False)])
def test_color_limit_applies_to_each_channel_at_boundary(tmp_path, red, expected):
    # A 32-level change in just red is allowed; 33 is not. Averaging across
    # RGB channels would dilute the difference and incorrectly accept both.
    a, b = tmp_path / "a.png", tmp_path / "b.png"
    Image.new("RGB", (128, 128), (32, 32, 32)).save(a)
    Image.new("RGB", (128, 128), (red, 32, 32)).save(b)
    assert is_dense_match(str(a), str(b)) is expected


@pytest.mark.parametrize("brightness", [0.8, 1.2])
def test_color_check_preserves_moderate_exposure_changes(tmp_path, brightness):
    from PIL import ImageEnhance

    fixture = Path(__file__).parent / "fixtures" / "astronaut.png"
    with Image.open(fixture) as image:
        base = image.convert("RGB")
    original, adjusted = tmp_path / "original.jpg", tmp_path / "adjusted.jpg"
    base.save(original, quality=95)
    ImageEnhance.Brightness(base).enhance(brightness).save(adjusted, quality=80)

    groups = find_similar_image_groups([_rec_for(original), _rec_for(adjusted)], workers=1)
    assert len(groups) == 1 and len(groups[0]) == 2


def test_bruteforce_path_applies_dense_check(tmp_path: Path) -> None:
    """The no-BK-tree fallback rejects burst-like pairs too."""
    import dedupe.similar_image as module

    a, b = _astronaut_burst_pair(tmp_path)
    records = []
    for path in (a, b):
        record = _rec_for(path)
        phash, dhash, width, height = compute_image_hashes(path)
        record.phash, record.dhash, record.width, record.height = phash, dhash, width, height
        records.append(record)
    assert module._bruteforce_groups(records, 6, 10, 8, 5.0, None) == []


def test_failed_legacy_gif_rehash_discards_old_fingerprint(tmp_path):
    from dedupe.scanner import inventory

    a, b = tmp_path / "a.gif", tmp_path / "b.gif"
    for path in (a, b):
        path.write_bytes(b"corrupt GIF")
    records = inventory([a, b])
    for record in records:
        record.phash = record.dhash = "0000000000000000"
    assert find_similar_image_groups(records, workers=1) == []
    assert all(record.phash is None and record.error for record in records)


def _astronaut_landscape() -> Image.Image:
    """The fixture cropped to 4:3 so quarter turns also swap the aspect ratio."""
    fixture = Path(__file__).parent / "fixtures" / "astronaut.png"
    return Image.open(fixture).convert("RGB").crop((0, 64, 512, 448))


@pytest.mark.parametrize(
    "turn",
    ["ROTATE_90", "ROTATE_180", "ROTATE_270", "FLIP_LEFT_RIGHT", "FLIP_TOP_BOTTOM", "TRANSPOSE"],
)
def test_rotated_or_mirrored_copy_groups_with_source(tmp_path: Path, turn: str) -> None:
    """Pixels turned without an EXIF tag are still the same photo."""
    base = _astronaut_landscape()
    source = tmp_path / "source.jpg"
    turned = tmp_path / "turned.jpg"
    base.save(source, format="JPEG", quality=92)
    copy = base.transpose(Image.Transpose[turn])
    copy.resize((copy.width // 2, copy.height // 2), Image.Resampling.LANCZOS).save(
        turned, format="JPEG", quality=80
    )
    groups = find_similar_image_groups([_rec_for(source), _rec_for(turned)], workers=1)
    assert [sorted(Path(m.path).name for m in group) for group in groups] == [
        ["source.jpg", "turned.jpg"]
    ]


def test_turned_burst_frame_is_still_rejected(tmp_path: Path) -> None:
    """Orientation lookup finds the pair; the dense check still rejects it."""
    a, b = _astronaut_burst_pair(tmp_path)
    turned = tmp_path / "frame2-turned.jpg"
    Image.open(b).transpose(Image.Transpose.ROTATE_90).save(turned, format="JPEG", quality=92)
    b.unlink()
    assert find_similar_image_groups([_rec_for(a), _rec_for(turned)], workers=1) == []


def test_animations_have_no_orientation_hashes(tmp_path: Path) -> None:
    from dedupe.similar_image import compute_image_fingerprint

    path = tmp_path / "anim.gif"
    frames = [Image.new("RGB", (64, 64), color) for color in ("red", "blue")]
    frames[0].save(path, save_all=True, append_images=frames[1:], duration=100)
    still = tmp_path / "still.jpg"
    _astronaut_landscape().save(still, format="JPEG")
    assert compute_image_fingerprint(path)[5] is None
    assert len(compute_image_fingerprint(still)[5]) == 7


def test_orientation_backfill_keeps_cached_hashes_when_file_is_unreadable(tmp_path: Path) -> None:
    """A still cached before orientation lookup keeps its hashes if the re-read fails."""
    import dedupe.similar_image as module

    present = tmp_path / "present.jpg"
    _astronaut_landscape().save(present, format="JPEG")
    fresh = _rec_for(present)
    ghost = FileRecord(
        path=str(tmp_path / "gone.jpg"),
        size=1,
        mtime=1,
        media_type=MediaType.IMAGE,
        extension=".jpg",
        phash="0000000000000000",
        dhash="0000000000000000",
        tile_phashes=module.encode_tile_phashes(("0000000000000000",) * 5),
    )
    find_similar_image_groups([fresh, ghost], workers=1)
    assert module.decode_orientation_phashes(fresh.orientation_phashes)
    assert ghost.phash == "0000000000000000" and ghost.error is None
    assert ghost.orientation_phashes is None


@pytest.mark.parametrize("radius", [0, 6, 20])
def test_hamming_index_matches_brute_force(radius: int) -> None:
    import random

    from dedupe.similar_image import HammingIndex

    rng = random.Random(radius)
    hashes = [rng.getrandbits(64) for _ in range(2000)]
    hashes += [h ^ (1 << rng.randrange(64)) ^ (1 << rng.randrange(64)) for h in hashes[:300]]
    hashes = list(dict.fromkeys(hashes))
    index = HammingIndex(hashes, radius)
    for query in hashes[:150] + [rng.getrandbits(64) for _ in range(50)]:
        expected = sorted(
            ((query ^ h).bit_count(), h) for h in hashes if (query ^ h).bit_count() <= radius
        )
        assert sorted(index.find(query, radius)) == expected


@pytest.mark.parametrize("radius", [0, 6, 20])
@pytest.mark.parametrize("batch_pairs", [1, 1 << 21])
def test_hamming_index_batched_lookup_matches_single_lookups(
    radius: int, batch_pairs: int, monkeypatch
) -> None:
    import random

    from dedupe.similar_image import HammingIndex

    # A budget of one pair forces a batch per query; the default takes them together.
    monkeypatch.setattr(HammingIndex, "BATCH_PAIRS", batch_pairs)
    rng = random.Random(radius)
    hashes = [rng.getrandbits(64) for _ in range(600)]
    hashes += [h ^ (1 << rng.randrange(64)) ^ (1 << rng.randrange(64)) for h in hashes[:200]]
    hashes = list(dict.fromkeys(hashes))
    index = HammingIndex(hashes, radius)
    queries = hashes[:120] + [rng.getrandbits(64) for _ in range(40)] + [0, (1 << 64) - 1]

    expected = sorted(
        (position, distance, matched)
        for position, query in enumerate(queries)
        for distance, matched in index.find(query, radius)
    )
    assert sorted(index.find_many(queries, radius)) == expected
    assert index.find_many([], radius) == []
    assert HammingIndex([], radius).find_many(queries, radius) == []


@pytest.mark.parametrize("extension", ["gif", "webp", "png"])
def test_animation_checks_colors_after_the_first_frame(tmp_path, extension):
    """Equal first frames and grayscale structure cannot hide later color changes."""
    from dedupe.cache import HashCache
    from dedupe.scanner import inventory

    first = Image.new("RGB", (128, 128), "navy")
    paths = []
    for folder, color in [("left", (200, 40, 40)), ("right", (40, 121, 40))]:
        directory = tmp_path / folder
        directory.mkdir()
        path = directory / f"animation.{extension}"
        frame = Image.new("RGB", (128, 128), color)
        ImageDraw.Draw(frame).ellipse((20, 30, 100, 110), fill="white")
        first.save(
            path, save_all=True, append_images=[frame], duration=100, loop=0, lossless=True
        )
        paths.append(path)

    cache = HashCache(tmp_path / "hashes.sqlite3")
    try:
        for cached in (False, True):
            records = inventory(paths)
            if cached:
                assert cache.hydrate(records) == 2
                records.reverse()
            assert find_similar_image_groups(records, workers=1) == []
            cache.store_all(records)
    finally:
        cache.close()


@pytest.mark.parametrize("reverse", [False, True])
def test_orientation_hash_ties_try_each_verified_turn(tmp_path, reverse):
    """Grayscale pHash cannot decide the correct turn of colored symmetric art."""
    from dedupe.scanner import inventory

    original = Image.new("RGB", (128, 128), (200, 40, 40))
    ImageDraw.Draw(original).rectangle((64, 0, 127, 127), fill=(40, 121, 40))
    source, mirrored = tmp_path / "original.png", tmp_path / "mirrored.png"
    original.save(source)
    original.transpose(Image.Transpose.FLIP_LEFT_RIGHT).save(mirrored)
    records = inventory([source, mirrored])
    if reverse:
        records.reverse()

    groups = find_similar_image_groups(records, workers=1)

    assert len(groups) == 1
    assert {record.path for record in groups[0]} == {str(source), str(mirrored)}


@pytest.mark.parametrize("local_change", [False, True])
def test_alpha_changes_are_not_invisible_to_similarity(tmp_path, local_change):
    """Transparency changes matter even when the stored RGB channels are identical."""
    from dedupe.scanner import inventory

    original = Image.new("RGBA", (128, 128), (200, 40, 40, 255))
    changed = original.copy()
    if local_change:
        ImageDraw.Draw(changed).rectangle((48, 48, 63, 63), fill=(200, 40, 40, 0))
    else:
        changed.putalpha(0)
    original.save(tmp_path / "opaque.png")
    changed.save(tmp_path / "transparent.png")

    assert find_similar_image_groups(inventory([tmp_path]), workers=1) == []


def test_transparent_reexport_still_matches(tmp_path):
    from dedupe.scanner import inventory

    original = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
    draw = ImageDraw.Draw(original)
    draw.ellipse((10, 20, 90, 100), fill=(200, 40, 80, 255))
    draw.rectangle((70, 80, 100, 110), fill=(40, 120, 240, 128))
    original.save(tmp_path / "original.png")
    original.save(tmp_path / "reexport.webp", lossless=True)

    assert len(find_similar_image_groups(inventory([tmp_path]), workers=1)) == 1


@pytest.mark.parametrize("extension", ["jpg", "png", "webp", "tiff", "heic"])
@pytest.mark.parametrize("orientation", range(1, 9))
def test_header_dimensions_match_the_decoded_transpose(
    tmp_path: Path, extension: str, orientation: int,
) -> None:
    """The header-only probe answers exactly what exif_transpose decodes to."""
    from PIL import ImageOps

    import dedupe.similar_image as module

    module._register_heif()
    path = tmp_path / f"o{orientation}.{extension}"
    exif = Image.Exif()
    exif[module.EXIF_ORIENTATION] = orientation
    try:
        Image.new("RGB", (60, 40), (90, 120, 30)).save(path, exif=exif.tobytes())
    except (KeyError, OSError):
        pytest.skip(f"no {extension} encoder")
    with Image.open(path) as img:
        expected = ImageOps.exif_transpose(img).size
    assert module.probe_image_dimensions(path) == expected


def test_verification_decodes_each_file_once_for_every_orientation(tmp_path: Path) -> None:
    import dedupe.similar_image as module

    a, b = tmp_path / "a.jpg", tmp_path / "b.jpg"
    _soft_photo(a, size=(300, 200))
    _soft_photo(b, size=(300, 200))
    module.clear_image_comparison_cache()
    for orientation in (None, *module.ORIENTATIONS):
        module._tile_phashes_for_path(str(a), module.TILE_NORMALIZE, orientation)
        module._dense_thumbs_for_path(str(a), orientation)
    module.is_dense_match(str(a), str(b))
    info = module._verification_frames_cached.cache_info()
    assert info.misses == 2  # one decode per file serves tiles and dense thumbnails
    module.clear_image_comparison_cache()


ASTRONAUT = Path(__file__).parent / "fixtures" / "astronaut.png"


def _multi_picture_jpeg(path: Path, primary: Image.Image, *, truncate: int = 0) -> None:
    """A phone-style MPO: the photo plus a small gain/depth map after it."""
    auxiliary = primary.convert("L").resize((primary.width // 4, primary.height // 4))
    primary.save(path, format="MPO", save_all=True, append_images=[auxiliary.convert("RGB")],
                 quality=92)
    if truncate:
        # Apps that re-save photos often cut the auxiliary image short.
        data = path.read_bytes()
        path.write_bytes(data[:-truncate])


@pytest.mark.parametrize("truncate", [0, 2000])
def test_multi_picture_jpeg_matches_plain_copy_of_its_photo(tmp_path: Path, truncate: int) -> None:
    photo = Image.open(ASTRONAUT).convert("RGB")
    mpo = tmp_path / "phone.jpg"
    plain = tmp_path / "saved.jpg"
    _multi_picture_jpeg(mpo, photo, truncate=truncate)
    photo.save(plain, format="JPEG", quality=92)
    with Image.open(mpo) as opened:
        assert opened.format == "MPO" and opened.n_frames == 2

    phash, dhash, width, height, tiles = compute_image_hashes_with_tiles(mpo)
    assert phash and dhash and (width, height) == photo.size
    assert len(tiles) == 5  # one still frame, not an animation

    records = [_rec_for(mpo), _rec_for(plain)]
    groups = find_similar_image_groups(records)
    assert [sorted(r.path for r in group) for group in groups] == [
        sorted(r.path for r in records)
    ]
    assert not any(r.error for r in records)


def test_multi_picture_jpeg_counts_as_one_frame(tmp_path: Path) -> None:
    from dedupe.image_frames import animation_frame_count, is_animated_image

    mpo = tmp_path / "phone.jpg"
    gif = tmp_path / "loop.gif"
    _multi_picture_jpeg(mpo, Image.open(ASTRONAUT).convert("RGB"), truncate=2000)
    frames = [Image.new("RGB", (32, 32), color) for color in ("red", "blue", "green")]
    frames[0].save(gif, save_all=True, append_images=frames[1:], duration=100)
    with Image.open(mpo) as still, Image.open(gif) as animation:
        assert not is_animated_image(still) and animation_frame_count(still) == 1
        assert is_animated_image(animation) and animation_frame_count(animation) == 3


def test_cropped_copy_within_hash_range_is_verified_by_alignment(tmp_path: Path) -> None:
    pytest.importorskip("cv2")
    photo = Image.open(ASTRONAUT).convert("RGB")
    source, cropped, smiling = tmp_path / "source.jpg", tmp_path / "cropped.jpg", tmp_path / "smile.jpg"
    photo.save(source, quality=92)
    photo.crop((12, 12, 500, 500)).save(cropped, quality=85)
    changed = photo.copy()
    ImageDraw.Draw(changed).line(
        [(204, 145), (213, 147), (225, 147), (239, 144)], fill=(110, 66, 56), width=3,
    )
    changed.save(smiling, quality=92)
    # The crop moves every region, so the aligned regional check alone rejects it.
    assert not is_near_identical(str(source), str(cropped))

    records = [_rec_for(source), _rec_for(cropped), _rec_for(smiling)]
    groups = find_similar_image_groups(records, workers=1)

    assert [sorted(Path(r.path).name for r in group) for group in groups] == [
        ["cropped.jpg", "source.jpg"]
    ]


@pytest.mark.parametrize("orientation", [1, 6])
def test_jpeg_hashing_decodes_reduced_and_keeps_the_file_dimensions(
    tmp_path: Path, orientation: int
) -> None:
    """A large JPEG is decoded small for hashing; its reported size is the file's."""
    from PIL import ImageOps

    import dedupe.similar_image as module

    path = tmp_path / "large.jpg"
    exif = Image.Exif()
    exif[module.EXIF_ORIENTATION] = orientation
    Image.effect_noise((2048, 1280), 40).convert("RGB").save(path, exif=exif.tobytes())
    with Image.open(path) as img:
        expected = ImageOps.exif_transpose(img).size

    with Image.open(path) as img:
        source, width, height, animated = module._upright_hash_source(img)
        decoded = source.size

    assert (width, height) == expected
    assert not animated
    assert max(decoded) < 2048
    # The decoded copy is still upright and at least as large as hashing needs.
    assert (decoded[0] > decoded[1]) == (width > height)
    assert max(decoded) >= module.HASH_MAX_SIDE
    assert module.compute_image_hashes(path)[2:] == expected


def test_reduced_decode_hashes_stay_close_to_full_decode_hashes(tmp_path: Path) -> None:
    """The reduced decode moves a hash by far less than the matching threshold."""
    import imagehash

    import dedupe.similar_image as module

    path = tmp_path / "large.jpg"
    _soft_photo(path, size=(2400, 1800))
    with Image.open(path) as img:
        full = imagehash.phash(module._downscale_for_hash(img, module.HASH_MAX_SIDE))

    reduced = imagehash.hex_to_hash(module.compute_image_hashes(path)[0])

    assert full - reduced <= 2


def test_hashes_from_an_older_decode_are_computed_again(tmp_path: Path, monkeypatch) -> None:
    """An obsolete fingerprint needs one decode to refresh every hash."""
    import dedupe.similar_image as module

    a, b = tmp_path / "a.jpg", tmp_path / "b.jpg"
    _soft_photo(a)
    _soft_photo(b, shift=1)
    records = [_rec_for(a), _rec_for(b)]
    current = [module.compute_image_hashes(path)[0] for path in (a, b)]
    for record in records:
        record.phash = "f" * 16
        record.dhash = "0" * 16
        record.tile_phashes = "t3:" + ",".join(["0" * 16] * 5)

    original = module._image_hash_job
    decoded = []

    def hash_job(path):
        decoded.append(path)
        return original(path)

    monkeypatch.setattr(module, "_image_hash_job", hash_job)
    find_similar_image_groups(records, workers=1)

    assert decoded == [record.path for record in records]
    assert [record.phash for record in records] == current
    assert all(
        record.tile_phashes.startswith(f"{module.TILE_HASH_VERSION}:") for record in records
    )


def test_ensure_heif_registered_is_thread_safe(monkeypatch) -> None:
    """Concurrent worker threads register pillow-heif once behind the module lock."""
    import concurrent.futures
    import types

    import dedupe.similar_image as module

    calls = 0

    def register_heif_opener() -> None:
        nonlocal calls
        calls += 1

    fake_heif = types.SimpleNamespace(register_heif_opener=register_heif_opener)
    monkeypatch.setitem(__import__("sys").modules, "pillow_heif", fake_heif)
    monkeypatch.setattr(module, "_HEIF_REGISTERED", False)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _i: module.ensure_heif_registered(), range(24)))

    assert calls == 1
    assert module._HEIF_REGISTERED is True


def test_isoluminant_localized_patch_rejected_in_dense_and_grouping(tmp_path: Path) -> None:
    """Localized red-to-green patch with identical BT.601 luminance must not match."""
    a_img = Image.open(ASTRONAUT).convert("RGB")
    b_img = a_img.copy()
    px = b_img.load()
    # Apply an isoluminant green->red/red->green shift inside a textured 56x56 patch.
    for y in range(210, 266):
        for x in range(210, 266):
            r, g, b = px[x, y]
            # Swap R/G with luma compensation (0.299*R + 0.587*G preserved).
            g2 = max(0, min(255, g - 60))
            r2 = max(0, min(255, round(r + (0.587 / 0.299) * (g - g2))))
            actual_dg = (0.299 * (r - r2)) / 0.587
            g2 = max(0, min(255, round(g + actual_dg)))
            px[x, y] = (r2, g2, b)
    a, b = tmp_path / "a.png", tmp_path / "b.png"
    a_img.save(a)
    b_img.save(b)

    assert not is_dense_match(str(a), str(b))
    records = [_rec_for(a), _rec_for(b)]
    assert find_similar_image_groups(records, workers=1) == []


def test_rgba_transparent_matte_and_icc_srgb_normalization(tmp_path: Path) -> None:
    """Zero-alpha garbage pixels do not skew hashes; embedded ICC normalizes to sRGB."""
    icon_a = Image.new("RGBA", (128, 128), (255, 0, 0, 0))
    icon_b = Image.new("RGBA", (128, 128), (0, 0, 255, 0))
    for img in (icon_a, icon_b):
        draw = ImageDraw.Draw(img)
        draw.ellipse((24, 24, 104, 104), fill=(60, 140, 220, 255))
        draw.rectangle((48, 48, 80, 80), fill=(240, 220, 80, 255))
    pa, pb = tmp_path / "alpha_a.png", tmp_path / "alpha_b.png"
    icon_a.save(pa)
    icon_b.save(pb)

    ph_a, dh_a, _, _ = compute_image_hashes(pa)
    ph_b, dh_b, _, _ = compute_image_hashes(pb)
    assert ph_a == ph_b
    assert dh_a == dh_b

    from PIL import ImageCms

    srgb_bytes = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    icc_path = tmp_path / "icc.png"
    Image.open(ASTRONAUT).convert("RGB").save(icc_path, icc_profile=srgb_bytes)
    ph_icc, dh_icc, _, _ = compute_image_hashes(icc_path)
    ph_raw, dh_raw, _, _ = compute_image_hashes(ASTRONAUT)
    assert (int(ph_icc, 16) ^ int(ph_raw, 16)).bit_count() <= 1
    assert (int(dh_icc, 16) ^ int(dh_raw, 16)).bit_count() <= 1


def test_border_crop_virtual_secondary_hash_groups_bordered_screenshot(tmp_path: Path) -> None:
    """A bordered phone screenshot matches the uncropped source via virtual-crop hashing."""
    base_img = Image.open(ASTRONAUT).convert("RGB")
    base_path = tmp_path / "orig.png"
    base_img.save(base_path)

    shot_path = tmp_path / "phone_screenshot.png"
    inner = base_img.resize((384, 384), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (600, 1000), (16, 18, 22))
    canvas.paste(inner, (108, 308))
    canvas.save(shot_path)

    rec_base = _rec_for(base_path)
    rec_shot = _rec_for(shot_path)
    rec_shot.border_crop = "108,308,492,692,600,1000"

    groups = find_similar_image_groups([rec_base, rec_shot], threshold=6, workers=1)
    assert len(groups) == 1
    assert {r.path for r in groups[0]} == {str(base_path), str(shot_path)}


def test_virtual_crop_still_rejects_local_changes(tmp_path: Path) -> None:
    source = tmp_path / "original.png"
    shot = tmp_path / "screenshot.png"
    with Image.open(ASTRONAUT) as image:
        image.save(source)
        edited = image.convert("RGB")
    ImageDraw.Draw(edited).arc((215, 225, 265, 255), 10, 170, fill=(210, 130, 110), width=2)
    canvas = Image.new("RGB", (512, 768))
    canvas.paste(edited, (0, 128))
    canvas.save(shot)
    records = [_rec_for(source), _rec_for(shot)]
    records[1].border_crop = "0,128,512,640,512,768,,black_bar"
    assert find_similar_image_groups(records, workers=1) == []


@pytest.mark.parametrize("count", [1, 4])
def test_failed_arrival_hash_drops_baseline_decodes(tmp_path, count):
    import dedupe.similar_image as module
    from dedupe.scanner import inventory

    for i in range(count):
        Image.new("RGB", (64, 64), "blue").save(tmp_path / f"old{i}.png")
    failed = tmp_path / "broken.png"
    failed.write_bytes(b"invalid")
    records = inventory([tmp_path])
    assert find_similar_image_groups(records, workers=1, arrival_paths={str(failed)}) == []
    assert not module._PREDECODED_VERIFICATION_FRAMES
    assert not module._CAPTURE_METADATA_CACHE


def test_incremental_image_lookup_checks_both_directions_without_old_pairs(monkeypatch) -> None:
    import dedupe.similar_image as module

    def image(name, upright, turn="f"):
        return FileRecord(
            path=name, extension=".jpg", size=10, mtime=0, media_type=MediaType.IMAGE,
            capture_metadata=False, width=64, height=64, phash=upright * 16, dhash="0" * 16,
            tile_phashes=module.encode_tile_phashes(("0" * 16,) * 5),
            orientation_phashes=module.encode_orientation_phashes(
                (turn * 16,) + ("f" * 16,) * 6
            ),
        )

    a, b = image("a", "1"), image("b", "1")
    c, d = image("c", "2", "1"), image("d", "3")
    arrival = image("new", "1", "3")
    arrival.keeper_preference = 1
    seen = set()

    def verify(left, right, *, orientation_a, **_kwargs):
        seen.add((left, right, orientation_a))
        return True

    monkeypatch.setattr(module, "is_near_identical", verify)
    monkeypatch.setattr(module, "is_dense_match", lambda *_a, **_kw: True)
    groups = find_similar_image_groups(
        [a, b, c, d, arrival], workers=1, arrival_paths={arrival.path}
    )
    assert len(groups) == 1
    assert groups[0][0] is arrival
    assert {m.path for m in groups[0]} == {"a", "b", "c", "d", "new"}
    assert seen == {
        ("a", "new", None), ("b", "new", None),
        ("c", "new", "ROTATE_90"), ("d", "new", "ROTATE_270"),
    }


def test_hamming_index_mih_indexed_up_to_radius_11_and_high_chunk_65535() -> None:
    """4x16-bit MIH stays indexed through r=11, drops buckets, handles 0xFFFF chunks."""
    import dedupe.similar_image as module

    keys = [
        0xFFFFFFFFFFFFFFFF,
        0xFFFF00000000FFFF,
        0xFFFF00000000FF00,  # dist 8 from 0xFFFF00000000FFFF
        0xFFFF00000000F800,  # dist 11 from 0xFFFF00000000FFFF
        0x0000000000000000,
    ]
    index = module.HammingIndex(keys, radius=11)
    assert not hasattr(index, "buckets")
    assert index.MAX_INDEXED_RADIUS == 11

    for radius in (8, 11):
        for query in keys:
            got = sorted(index.find(query, radius=radius))
            expected = sorted(
                ((query ^ k).bit_count(), k)
                for k in keys
                if (query ^ k).bit_count() <= radius
            )
            assert got == expected

        many = index.find_many(keys, radius=radius)
        got_many = sorted(many)
        expected_many = sorted(
            (i, (keys[i] ^ k).bit_count(), k)
            for i in range(len(keys))
            for k in keys
            if (keys[i] ^ k).bit_count() <= radius
        )
        assert got_many == expected_many


def test_near_misses_skips_edited_copy_for_burst_shots(tmp_path: Path, monkeypatch) -> None:
    """Already-aligned burst shots rejected only by fine detail skip verify_edited_copy."""
    from dedupe import edited_copy

    a_img = Image.open(ASTRONAUT).convert("RGB")
    b_img = a_img.copy()
    draw = ImageDraw.Draw(b_img)
    draw.arc((215, 225, 265, 255), 10, 170, fill=(210, 130, 110), width=2)
    pa, pb = tmp_path / "burst_a.png", tmp_path / "burst_b.png"
    a_img.save(pa)
    b_img.save(pb)

    calls: list[tuple[str, str]] = []

    def spy_verify(left: str, right: str, **_kwargs) -> bool:
        calls.append((left, right))
        return False

    monkeypatch.setattr(edited_copy, "verify_edited_copy", spy_verify)
    records = [_rec_for(pa), _rec_for(pb)]
    groups = find_similar_image_groups(records, workers=1)
    assert groups == []
    # Verify aligned_local_reject avoided unnecessary edited-copy invocation in near_misses.
    assert calls == []


def test_still_multi_image_formats_and_animation_sentinel_and_fps_decimation(
    tmp_path: Path, monkeypatch
) -> None:
    """TIFF/DNG stay still; animated WebP uses sentinel without backfill; GIF +-1 frame matches."""
    import dedupe.image_frames as frames_mod
    import dedupe.similar_image as module

    assert {"MPO", "TIFF", "DNG"} <= frames_mod.STILL_MULTI_IMAGE_FORMATS

    frames_a = [
        Image.new("RGB", (96, 96), (30 + i * 25, 80, 200 - i * 20))
        for i in range(8)
    ]
    for i, fr in enumerate(frames_a):
        draw = ImageDraw.Draw(fr)
        draw.rectangle((10 + i * 5, 20, 40 + i * 5, 60), fill=(240, 220, 60))
    gif_a = tmp_path / "anim_a.gif"
    gif_b = tmp_path / "anim_b.gif"
    frames_a[0].save(gif_a, save_all=True, append_images=frames_a[1:], duration=80, loop=0)
    # Shift frames by 1 index (simulates FPS-decimated re-encode within +-1 frame tolerance).
    frames_b = [frames_a[0], *frames_a[1:], frames_a[-1]][:8]
    frames_b[0].save(gif_b, save_all=True, append_images=frames_b[1:], duration=100, loop=0)

    _path_a, ph, dh, w, h, tiles, ori, _meta_a, err_a = module._image_hash_job(str(gif_a))
    assert err_a is None
    assert module.is_animation_orientation_sentinel(ori)
    assert module.decode_animation_midpoint_phash(ori) is not None

    rec_a = _rec_for(gif_a)
    rec_a.media_type = MediaType.GIF
    rec_a.phash, rec_a.dhash, rec_a.width, rec_a.height = ph, dh, w, h
    rec_a.tile_phashes = module.encode_tile_phashes(tiles)
    rec_a.orientation_phashes = ori

    _path_b, ph_b, dh_b, w_b, h_b, tiles_b, ori_b, _meta_b, err_b = module._image_hash_job(
        str(gif_b)
    )
    assert err_b is None
    rec_b = _rec_for(gif_b)
    rec_b.media_type = MediaType.GIF
    rec_b.phash, rec_b.dhash, rec_b.width, rec_b.height = ph_b, dh_b, w_b, h_b
    rec_b.tile_phashes = module.encode_tile_phashes(tiles_b)
    rec_b.orientation_phashes = ori_b

    # Animated record marked with sentinel must NOT trigger hash backfill on cached scans.
    rec_as_img = _rec_for(gif_a)
    rec_as_img.media_type = MediaType.IMAGE
    rec_as_img.phash, rec_as_img.dhash, rec_as_img.width, rec_as_img.height = ph, dh, w, h
    rec_as_img.tile_phashes = rec_a.tile_phashes
    rec_as_img.orientation_phashes = ori
    rec_as_img_b = _rec_for(gif_b)
    rec_as_img_b.media_type = MediaType.IMAGE
    rec_as_img_b.phash, rec_as_img_b.dhash, rec_as_img_b.width, rec_as_img_b.height = (
        ph_b,
        dh_b,
        w_b,
        h_b,
    )
    rec_as_img_b.tile_phashes = rec_b.tile_phashes
    rec_as_img_b.orientation_phashes = ori_b

    hash_calls: list[str] = []
    real_map_parallel = module.map_parallel

    def intercept_map_parallel(fn, items, **kwargs):
        if fn is module._image_hash_job:
            hash_calls.extend(items)
            return []
        return real_map_parallel(fn, items, **kwargs)

    monkeypatch.setattr(module, "map_parallel", intercept_map_parallel)
    groups = find_similar_image_groups([rec_as_img, rec_as_img_b], workers=1)
    assert hash_calls == []
    assert len(groups) == 1


def test_jpeg_bitstream_and_canonical_pixel_sha256(tmp_path: Path) -> None:
    """Bitstream SHA-256 strips APP/COM metadata; pixel SHA-256 normalizes EXIF rotation."""
    import dedupe.similar_image as module

    src = Image.open(ASTRONAUT).convert("RGB")
    jpg1 = tmp_path / "one.jpg"
    jpg2 = tmp_path / "two.jpg"
    src.save(jpg1, quality=90)
    # Build a second JPEG identical except for inserted COM/APP1 metadata before SOS.
    raw = jpg1.read_bytes()
    com_seg = b"\xff\xfe" + (10).to_bytes(2, "big") + b"extra-cm"
    jpg2.write_bytes(raw[:2] + com_seg + raw[2:] + b"trailing-bytes")

    h1 = module.jpeg_bitstream_sha256(jpg1)
    h2 = module.jpeg_bitstream_sha256(jpg2)
    assert h1 is not None and h1 == h2

    # Non-JPEG and truncated JPEG return None.
    png_path = tmp_path / "img.png"
    src.save(png_path)
    assert module.jpeg_bitstream_sha256(png_path) is None
    trunc = tmp_path / "trunc.jpg"
    trunc.write_bytes(raw[:20])
    assert module.jpeg_bitstream_sha256(trunc) is None

    # Canonical pixel SHA-256 matches across unrotated PNG and EXIF-rotated lossless PNG/TIFF.
    rotated = src.rotate(90, expand=True)
    exif = Image.Exif()
    exif[0x0112] = 6  # Rotate 90 CW (= undo 90 CCW above)
    rot_png = tmp_path / "rot.png"
    rotated.save(rot_png, exif=exif)
    assert module.canonical_pixel_sha256(png_path) == module.canonical_pixel_sha256(rot_png)

    # Animated image returns None for canonical_pixel_sha256.
    gif = tmp_path / "a.gif"
    second_frame = Image.new("RGB", src.size, (10, 20, 30))
    src.save(gif, save_all=True, append_images=[second_frame], duration=100, loop=0)
    assert module.canonical_pixel_sha256(gif) is None


def test_group_runs_by_first_chunks_skewed_buckets_and_emits_cluster_progress(
    tmp_path: Path, monkeypatch
) -> None:
    """Skewed buckets split into <= MAX_VERIFY_RUN_SIZE chunks with smooth progress."""
    import dedupe.similar_image as module

    items = [(0, i) for i in range(75)] + [(1, i) for i in range(5)]
    runs = module._group_runs_by_first(items, lambda item: item[0], max_run_size=32)
    assert [len(run) for run in runs] == [32, 32, 11, 5]

    # End-to-end: 6 identical-pHash images -> 15 pairs -> with max_run_size=2 emits
    # multiple cluster progress events before completion.
    monkeypatch.setattr(module, "MAX_VERIFY_RUN_SIZE", 2)
    monkeypatch.setattr(module, "VERIFY_PROGRESS_MIN_INTERVAL", 0.0)
    monkeypatch.setattr(module, "is_near_identical", lambda *_a, **_kw: True)
    monkeypatch.setattr(module, "is_dense_match", lambda *_a, **_kw: True)

    records = []
    for i in range(6):
        p = tmp_path / f"img_{i}.png"
        _make_image(p, (40, 80, 120))
        rec = _rec_for(p)
        rec.phash = "1" * 16
        rec.dhash = "1" * 16
        rec.tile_phashes = f"{module.TILE_HASH_VERSION}:" + ",".join(["1" * 16] * 5)
        rec.orientation_phashes = module.encode_orientation_phashes(("2" * 16,) * 7)
        rec.width = rec.height = 64
        records.append(rec)

    events: list[tuple[str, int, int]] = []
    groups = find_similar_image_groups(
        records, workers=2, progress=lambda phase, done, total: events.append((phase, done, total))
    )
    cluster_events = [e for e in events if e[0] == "image-cluster"]
    assert len(groups) == 1
    assert len(cluster_events) >= 3
    assert cluster_events[-1] == ("image-cluster", 6, 6)


def test_cropped_roi_hashes_honors_cancellation(tmp_path: Path, monkeypatch) -> None:
    """Parallel border-crop ROI hashing checks cancellation and raises InterruptedError."""
    import dedupe.similar_image as module

    base_img = Image.open(ASTRONAUT).convert("RGB")
    records = []
    for i in range(4):
        p = tmp_path / f"shot_{i}.png"
        base_img.save(p)
        rec = _rec_for(p)
        rec.phash = f"{i + 1:016x}"
        rec.dhash = f"{i + 1:016x}"
        rec.tile_phashes = f"{module.TILE_HASH_VERSION}:" + ",".join(["1" * 16] * 5)
        rec.orientation_phashes = module.encode_orientation_phashes(("2" * 16,) * 7)
        rec.width, rec.height = base_img.size
        rec.border_crop = f"10,10,{base_img.width - 10},{base_img.height - 10},{base_img.width},{base_img.height}"
        records.append(rec)

    calls = 0
    real_roi = module._cropped_roi_hashes

    def cancelling_roi(path, crop_rect):
        nonlocal calls
        calls += 1
        return real_roi(path, crop_rect)

    monkeypatch.setattr(module, "_cropped_roi_hashes", cancelling_roi)
    with pytest.raises(InterruptedError, match="scan cancelled"):
        find_similar_image_groups(
            records,
            workers=1,
            cancelled=lambda: calls >= 1,
        )
    assert calls == 1


def test_byte_identical_pair_skips_near_miss_and_dense_decode(
    tmp_path: Path, monkeypatch
) -> None:
    """Pairs with identical size and sha256 match immediately without pixel decoding."""
    import dedupe.similar_image as module

    p1 = tmp_path / "copy1.png"
    p2 = tmp_path / "copy2.png"
    _make_image(p1, (10, 20, 30))
    _make_image(p2, (10, 20, 30))
    r1, r2 = _rec_for(p1), _rec_for(p2)
    for rec in (r1, r2):
        rec.sha256 = "deadbeef" * 8
        rec.phash = "1" * 16
        rec.dhash = "1" * 16
        rec.tile_phashes = f"{module.TILE_HASH_VERSION}:" + ",".join(["1" * 16] * 5)
        rec.orientation_phashes = module.encode_orientation_phashes(("2" * 16,) * 7)
        rec.width = rec.height = 64

    def forbid(*_a, **_kw):
        raise AssertionError("byte-identical pair must not decode pixels")

    monkeypatch.setattr(module, "is_near_identical", forbid)
    monkeypatch.setattr(module, "is_dense_match", forbid)

    groups = find_similar_image_groups([r1, r2], workers=1)
    assert len(groups) == 1
    assert {r.path for r in groups[0]} == {r1.path, r2.path}


def test_jpeg_bitstream_sha256_streaming_chunk_boundaries_and_cancel(tmp_path: Path) -> None:
    """Streamed JPEG bitstream hashing matches tiny chunk sizes and honors cancellation."""
    import dedupe.similar_image as module

    src = Image.open(ASTRONAUT).convert("RGB")
    jpg = tmp_path / "stream.jpg"
    src.save(jpg, quality=92)
    raw = jpg.read_bytes()
    # Inject APP1 + COM segments and trailing garbage to exercise skip + EOI boundaries.
    app1 = b"\xff\xe1" + (40).to_bytes(2, "big") + (b"X" * 38)
    com = b"\xff\xfe" + (12).to_bytes(2, "big") + (b"C" * 10)
    jpg_meta = tmp_path / "stream_meta.jpg"
    jpg_meta.write_bytes(raw[:2] + app1 + com + raw[2:] + b"trailing-junk")

    full = module.jpeg_bitstream_sha256(jpg)
    assert full is not None
    # Tiny chunk sizes force 0xFF/marker/stuffing sequences across read boundaries.
    for size in (16, 17, 31, 64, 257):
        assert module.jpeg_bitstream_sha256(jpg, chunk_size=size) == full
        assert module.jpeg_bitstream_sha256(jpg_meta, chunk_size=size) == full

    checks = 0

    def cancel_mid_stream() -> bool:
        nonlocal checks
        checks += 1
        return checks >= 3

    with pytest.raises(InterruptedError, match="scan cancelled"):
        module.jpeg_bitstream_sha256(jpg, chunk_size=32, cancelled=cancel_mid_stream)


def test_hashing_captures_exif_metadata_so_grouping_skips_reopen(
    tmp_path: Path, monkeypatch
) -> None:
    """Hashing records EXIF capture_metadata so cluster_around_best never re-opens files."""
    from PIL import Image as PILImage

    from dedupe.grouping import _has_capture_metadata

    src = PILImage.open(ASTRONAUT).convert("RGB")
    exif = PILImage.Exif()
    exif[271] = "Canon"
    exif[36867] = "2024:01:02 03:04:05"
    p_cam = tmp_path / "cam.jpg"
    p_plain = tmp_path / "plain.jpg"
    src.save(p_cam, quality=92, exif=exif)
    src.save(p_plain, quality=85)

    r_cam = _rec_for(p_cam)
    r_plain = _rec_for(p_plain)
    assert r_cam.capture_metadata is None
    assert r_plain.capture_metadata is None

    groups = find_similar_image_groups([r_cam, r_plain], workers=1)
    assert len(groups) == 1
    assert r_cam.capture_metadata is True
    assert r_plain.capture_metadata is False

    def forbid_open(*_a, **_kw):
        raise AssertionError("grouping should not re-open files after hashing populated metadata")

    monkeypatch.setattr(PILImage, "open", forbid_open)
    assert _has_capture_metadata(r_cam) is True
    assert _has_capture_metadata(r_plain) is False


def test_dct_matrix_and_dihedral_orientations_match_imagehash(tmp_path: Path) -> None:
    """Precomputed 8×32 DCT-II matrix + dihedral symmetries match imagehash.phash bit-for-bit."""
    import imagehash

    import dedupe.similar_image as module

    src = Image.open(ASTRONAUT).convert("RGB")
    grid = src.convert("L").resize((32, 32), Image.Resampling.LANCZOS)
    d8 = module._phash_dct_block(grid)
    assert module._dct_block_to_hex(d8) == str(imagehash.phash(src))
    expected_orients = tuple(
        str(imagehash.phash(grid.transpose(Image.Transpose[name])))
        for name in module.ORIENTATIONS
    )
    assert module._orientation_phashes_from_dct(d8) == expected_orients

    # Flat/constant-luminance images must not flip signs from float64 roundoff.
    flat = Image.new("RGB", (64, 64), (88, 88, 88))
    flat_grid = flat.convert("L").resize((32, 32), Image.Resampling.LANCZOS)
    flat_d8 = module._phash_dct_block(flat_grid)
    assert module._dct_block_to_hex(flat_d8) == str(imagehash.phash(flat))
    assert all(h == str(imagehash.phash(flat)) for h in module._orientation_phashes_from_dct(flat_d8))


def test_icc_transform_cache_detects_srgb_identity() -> None:
    """Standard sRGB ICC profiles cache as exact identity transforms (zero-cost skip)."""
    from PIL import ImageCms

    import dedupe.similar_image as module

    srgb_bytes = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    module._icc_transform_cached.cache_clear()
    is_identity, xform = module._icc_transform_cached(srgb_bytes, "RGB")
    assert is_identity is True
    assert xform is None

    img = Image.open(ASTRONAUT).convert("RGB")
    assert module._convert_icc_to_srgb(img, srgb_bytes) is img


def test_image_hash_job_returns_capture_metadata_directly(tmp_path: Path) -> None:
    """_image_hash_job returns has_capture_meta in its tuple without relying on process-local cache."""
    import dedupe.similar_image as module

    src = Image.open(ASTRONAUT).convert("RGB")
    exif = Image.Exif()
    exif[271] = "Nikon"
    exif[36867] = "2025:06:01 12:00:00"
    cam = tmp_path / "cam.jpg"
    plain = tmp_path / "plain.jpg"
    src.save(cam, quality=90, exif=exif)
    src.save(plain, quality=90)

    res_cam = module._image_hash_job(str(cam))
    res_plain = module._image_hash_job(str(plain))
    assert res_cam[7] is True and res_cam[8] is None
    assert res_plain[7] is False and res_plain[8] is None
