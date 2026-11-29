"""Exact duplicate detection tests."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from dedupe.exact import (
    classify_pixel_exact_group,
    file_sha256,
    find_exact_groups,
    find_metadata_exact_groups,
)
from dedupe.models import FileRecord, MediaType, classify_media
from dedupe.scanner import inventory


def _write(p: Path, data: bytes) -> FileRecord:
    p.write_bytes(data)
    st = p.stat()
    return FileRecord(
        path=str(p.resolve()),
        size=st.st_size,
        mtime=st.st_mtime,
        media_type=MediaType.IMAGE,
        extension=p.suffix.lower(),
    )


def test_exact_finds_identical_bytes(tmp_path: Path) -> None:
    a = _write(tmp_path / "a.jpg", b"hello-image-content-12345")
    b = _write(tmp_path / "b.jpg", b"hello-image-content-12345")
    c = _write(tmp_path / "c.jpg", b"different-content-zzzz")

    groups = find_exact_groups([a, b, c])
    assert len(groups) == 1
    paths = {m.path for m in groups[0]}
    assert a.path in paths and b.path in paths
    assert c.path not in paths
    assert groups[0][0].sha256 == groups[0][1].sha256


def test_exact_different_size_never_grouped(tmp_path: Path) -> None:
    a = _write(tmp_path / "a.jpg", b"short")
    b = _write(tmp_path / "b.jpg", b"a much longer payload that differs in size")
    groups = find_exact_groups([a, b])
    assert groups == []


@pytest.mark.parametrize("workers", [1, 2])
def test_exact_matches_within_and_across_overlapping_roots(tmp_path, workers):
    first = tmp_path / "first"
    nested = first / "nested"
    second = tmp_path / "second"
    nested.mkdir(parents=True)
    second.mkdir()
    # Sharing the first 64 KiB is insufficient: only the complete copies match.
    prefix = b"x" * (64 * 1024)
    paths = [first / "original.jpg", nested / "copy.png", second / "renamed.jpg"]
    for path in paths:
        path.write_bytes(prefix + b"same tail")
    (second / "different.jpg").write_bytes(prefix + b"diff tail")
    records = inventory([first, nested, second, paths[0]])

    groups = find_exact_groups(records, workers=workers)

    assert len(records) == 4
    assert [{record.path for record in group} for group in groups] == [
        {str(path) for path in paths}
    ]


def test_repeated_file_and_folder_are_not_exact_duplicates(tmp_path):
    path = tmp_path / "single.jpg"
    path.write_bytes(b"only one physical file")

    records = inventory([path, path, tmp_path])

    assert len(records) == 1
    assert find_exact_groups(records) == []


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("size", [65535, 65536, 65537])
def test_exact_only_rereads_files_larger_than_prefix(tmp_path, monkeypatch, workers, size):
    import hashlib

    import dedupe.exact as module

    payload = b"x" * (size - 1) + b"a"
    a = _write(tmp_path / "a.jpg", payload)
    b = _write(tmp_path / "b.jpg", payload)
    different_tail = _write(tmp_path / "tail.jpg", b"x" * (size - 1) + b"b")
    different_prefix = _write(tmp_path / "prefix.jpg", b"y" * size)
    reads = []

    def full_hash(path):
        reads.append(str(path))
        return file_sha256(path)

    monkeypatch.setattr(module, "file_sha256", full_hash)
    groups = find_exact_groups([a, b, different_tail, different_prefix], workers=workers)

    assert [{rec.path for rec in group} for group in groups] == [{a.path, b.path}]
    assert a.sha256 == b.sha256 == hashlib.sha256(payload).hexdigest()
    assert set(reads) == ({a.path, b.path, different_tail.path} if size > 65536 else set())


def test_exact_custom_partial_hash_is_not_treated_as_full_hash(tmp_path):
    a = _write(tmp_path / "a.jpg", b"same-prefix-A")
    b = _write(tmp_path / "b.jpg", b"same-prefix-B")

    assert find_exact_groups([a, b], partial_fn=lambda _path: "same-prefix") == []
    assert a.sha256 != b.sha256


def test_exact_reuses_cached_complete_prefix_without_reading_files(tmp_path, monkeypatch):
    import hashlib

    import dedupe.exact as module
    from dedupe.cache import HashCache

    payload = b"complete small file"
    paths = [tmp_path / "a.jpg", tmp_path / "b.jpg"]
    for path in paths:
        path.write_bytes(payload)
    expected = hashlib.sha256(payload).hexdigest()
    records = inventory(paths)
    cache = HashCache(tmp_path / "hashes.sqlite3")
    try:
        for record in records:
            record.partial_hash = expected
        cache.store_all(records)
        fresh = inventory(paths)
        assert cache.hydrate(fresh) == 2
        assert all(record.sha256 is None for record in fresh)

        def unexpected_read(_path):
            pytest.fail("an unchanged small file with a complete cached prefix was re-read")

        monkeypatch.setattr(module, "file_partial_hash", unexpected_read)
        monkeypatch.setattr(module, "file_sha256", unexpected_read)
        groups = find_exact_groups(fresh, workers=2)

        assert [{record.path for record in group} for group in groups] == [set(map(str, paths))]
        assert all(record.sha256 == expected for record in fresh)
    finally:
        cache.close()


def test_inventory_classifies(tmp_path: Path) -> None:
    (tmp_path / "x.png").write_bytes(b"\x89PNG\r\n")
    (tmp_path / "y.gif").write_bytes(b"GIF89a")
    (tmp_path / "z.mp4").write_bytes(b"\x00\x00ftyp")
    (tmp_path / "notes.txt").write_text("skip me")

    recs = inventory([tmp_path])
    exts = {r.extension for r in recs}
    assert ".png" in exts
    assert ".gif" in exts
    assert ".mp4" in exts
    assert ".txt" not in exts
    assert classify_media(Path("foo.GIF")) == MediaType.GIF


def test_file_sha256_stable(tmp_path: Path) -> None:
    p = tmp_path / "f.bin"
    p.write_bytes(b"abc" * 1000)
    assert file_sha256(p) == file_sha256(p)


def test_inventory_skips_file_symlinks_and_honors_globs(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(b"outside")
    (root / "linked.jpg").symlink_to(outside)
    (root / "keep.jpg").write_bytes(b"keep")
    exports = root / "exports"
    exports.mkdir()
    (exports / "skip.jpg").write_bytes(b"skip")

    records = inventory([root], exclusions=["exports/**"])

    assert [Path(record.path).name for record in records] == ["keep.jpg"]
    assert all(root.resolve() in Path(record.path).parents for record in records)


def test_inventory_never_enters_photos_library_packages(tmp_path: Path) -> None:
    library = tmp_path / "Photos Library.photoslibrary"
    originals = library / "originals"
    originals.mkdir(parents=True)
    (originals / "managed.jpg").write_bytes(b"photos-managed")
    (tmp_path / "exported.jpg").write_bytes(b"safe-export")

    records = inventory([tmp_path])

    assert [Path(record.path).name for record in records] == ["exported.jpg"]


def test_inventory_skips_dedupe_quarantine(tmp_path: Path) -> None:
    quarantine = tmp_path / "_Dedupe Quarantine"
    quarantine.mkdir()
    (quarantine / "removed.jpg").write_bytes(b"quarantined")
    visible = tmp_path / "visible.jpg"
    visible.write_bytes(b"visible")

    records = inventory([tmp_path])

    assert [Path(record.path).name for record in records] == [visible.name]


def test_inventory_rejects_direct_photos_library_descendants(tmp_path: Path) -> None:
    originals = tmp_path / "Photos Library.photoslibrary" / "originals"
    originals.mkdir(parents=True)
    managed = originals / "managed.jpg"
    managed.write_bytes(b"photos-managed")

    assert inventory([originals]) == []
    assert inventory([managed]) == []


def test_large_prefix_collision_skips_full_sha256_when_middle_or_tail_differs(
    tmp_path: Path, monkeypatch
) -> None:
    import dedupe.exact as module

    size = 5 * 1024 * 1024
    head = b"H" * (128 * 1024)
    mid_same = b"M" * (128 * 1024)
    filler_zero = b"\x00" * (size // 2 - len(head))
    tail_pad = b"\x00" * (size - len(head) - len(filler_zero) - len(mid_same) - 1024)

    def make_file(name: str, mid_byte: bytes, tail_byte: bytes) -> FileRecord:
        p = tmp_path / name
        with open(p, "wb") as f:
            f.write(head)
            f.write(filler_zero)
            f.write(mid_byte * len(mid_same))
            f.write(tail_pad)
            f.write(tail_byte * 1024)
        st = p.stat()
        return FileRecord(
            path=str(p.resolve()),
            size=st.st_size,
            mtime=st.st_mtime,
            media_type=MediaType.VIDEO,
            extension=".mp4",
        )

    a = make_file("a.mp4", b"A", b"T")
    b = make_file("b.mp4", b"A", b"T")
    diff_mid = make_file("diff_mid.mp4", b"B", b"T")
    diff_tail = make_file("diff_tail.mp4", b"A", b"Z")

    digested_paths: list[str] = []
    real_file_digest = module.hashlib.file_digest

    def tracking_file_digest(fh, algo):
        digested_paths.append(fh.name)
        return real_file_digest(fh, algo)

    monkeypatch.setattr(module.hashlib, "file_digest", tracking_file_digest)

    # First check differing middle and tail alone -> 0 full file digests needed.
    assert find_exact_groups([a, diff_mid, diff_tail], workers=2) == []
    assert digested_paths == []

    # With identical b alongside differing files, only a and b read their full 5 MiB.
    groups = find_exact_groups([a, b, diff_mid, diff_tail], workers=2)
    assert [{r.path for r in g} for g in groups] == [{a.path, b.path}]
    assert sorted(digested_paths) == sorted([a.path, b.path])


def test_file_sha256_cooperatively_cancels_mid_stream(tmp_path: Path) -> None:
    p = tmp_path / "large.bin"
    p.write_bytes(b"a" * (3 * 1024 * 1024))
    checks = {"n": 0}

    def cancelled() -> bool:
        checks["n"] += 1
        return checks["n"] >= 2

    with pytest.raises(InterruptedError, match="scan cancelled"):
        file_sha256(p, cancelled=cancelled)


def test_sparse_transient_oserror_does_not_drop_readable_siblings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dedupe import exact as module

    payload = b"z" * (module.LARGE_SPARSE_FILTER_MIN_BYTES + 4096)
    a = _write(tmp_path / "a.mp4", payload)
    b = _write(tmp_path / "b.mp4", payload)
    gone_path = tmp_path / "gone.mp4"
    gone = _write(gone_path, payload)
    for rec in (a, b, gone):
        rec.media_type = MediaType.VIDEO
        rec.extension = ".mp4"
    # Simulate transient failure in sparse pass on `b` (kept eligible for full sha256)
    # and permanently missing `gone` (dropped during sha256 without losing `a` or `b`).
    gone_path.unlink()

    real_sparse = module._sparse_job

    def fake_sparse(item):
        if item[0] == b.path:
            return item[0], None
        return real_sparse(item)

    monkeypatch.setattr(module, "_sparse_job", fake_sparse)
    errs: list[str] = []
    groups = find_exact_groups([a, b, gone], workers=2, errors=errs)
    assert [{r.path for r in g} for g in groups] == [{a.path, b.path}]
    assert errs


def test_exact_skips_rereading_cached_sha256_and_reports_cached_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dedupe import exact as module

    payload = b"m" * (module.PARTIAL_SIZE + 4096)
    a = _write(tmp_path / "a.jpg", payload)
    b = _write(tmp_path / "b.jpg", payload)
    digest = file_sha256(a.path)
    a.partial_hash = "cached-ph"
    b.partial_hash = "cached-ph"
    a.sha256 = digest
    b.sha256 = digest

    def forbid_sha256(*_args, **_kwargs):
        raise AssertionError("sha256 should not be recomputed when already cached")

    monkeypatch.setattr(module, "file_sha256", forbid_sha256)
    events: list[tuple[str, int, int]] = []
    groups = find_exact_groups([a, b], progress=lambda *e: events.append(e))
    assert [{r.path for r in g} for g in groups] == [{a.path, b.path}]
    assert events[-1] == ("exact-full", 2, 2)


def test_pixel_exact_classifies_metadata_only_jpeg_duplicates(tmp_path: Path) -> None:
    img = Image.new("RGB", (64, 64), (10, 120, 210))
    exif_a = img.getexif()
    exif_a[0x010E] = "Original photo caption"
    exif_b = img.getexif()
    exif_b[0x010E] = "Re-exported copy with longer EXIF tag metadata"

    p_a = tmp_path / "a.jpg"
    p_b = tmp_path / "b.jpg"
    img.save(p_a, format="JPEG", quality=95, exif=exif_a.tobytes())
    # Strip/swap APP1 on raw JPEG copy so pixel bitstream matches identically while bytes differ.
    raw = p_a.read_bytes()
    app1_end = raw.find(b"\xff\xdb")
    assert app1_end > 2
    stripped = b"\xff\xd8" + b"\xff\xfe\x00\x0a" + b"COMMENT!" + raw[app1_end:]
    p_b.write_bytes(stripped)

    rec_a = _write(p_a, p_a.read_bytes())
    rec_b = _write(p_b, p_b.read_bytes())
    assert find_exact_groups([rec_a, rec_b]) == []
    rec_a.width = rec_b.width = 64
    rec_a.height = rec_b.height = 64
    rec_a.phash = rec_b.phash = "1" * 16

    basis, explanations = classify_pixel_exact_group(
        [rec_a, rec_b], keeper_path=rec_a.path
    )
    assert basis == "pixel_exact"
    assert rec_b.path in explanations

    meta_groups = find_metadata_exact_groups([rec_a, rec_b])
    assert [{r.path for r in g} for g in meta_groups] == [{rec_a.path, rec_b.path}]


def test_classify_pixel_exact_group_honors_cancel_and_skips_siblings_on_failed_keeper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dedupe.exact as exact_mod

    p_a = tmp_path / "a.png"
    p_b = tmp_path / "b.png"
    Image.new("RGB", (32, 32), (10, 20, 30)).save(p_a)
    Image.new("RGB", (32, 32), (10, 20, 30)).save(p_b)
    rec_a = _write(p_a, p_a.read_bytes())
    rec_b = _write(p_b, p_b.read_bytes())
    rec_a.width = rec_b.width = 32
    rec_a.height = rec_b.height = 32
    rec_a.phash = rec_b.phash = "1" * 16

    with pytest.raises(InterruptedError, match="scan cancelled"):
        classify_pixel_exact_group([rec_a, rec_b], keeper_path=rec_a.path, cancelled=lambda: True)

    called: list[str] = []

    def fail_keeper(path):
        called.append(str(path))

    monkeypatch.setattr(exact_mod, "canonical_pixel_sha256", fail_keeper)
    basis, explanations = classify_pixel_exact_group([rec_a, rec_b], keeper_path=rec_a.path)
    assert basis is None and explanations == {}
    assert called == [rec_a.path]


def test_file_sha256_fast_path_for_small_files_with_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Files <= 2 MiB use hashlib.file_digest even with a cancel callback, honoring pre-read cancel."""
    from dedupe import exact as module

    small = tmp_path / "small.bin"
    payload = b"hello world" * 1024
    small.write_bytes(payload)

    with pytest.raises(InterruptedError, match="scan cancelled"):
        file_sha256(small, cancelled=lambda: True)

    used_fast_path = []
    real_digest = module.hashlib.file_digest

    def spy_digest(fh, algo):
        used_fast_path.append(fh.name)
        return real_digest(fh, algo)

    monkeypatch.setattr(module.hashlib, "file_digest", spy_digest)
    got = file_sha256(small, cancelled=lambda: False)
    assert got == file_sha256(small)
    assert len(used_fast_path) == 2
