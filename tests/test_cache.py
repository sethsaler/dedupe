"""Hash cache identity and algorithm-version tests."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from dedupe.cache import CACHE_ALGORITHM_VERSION, HashCache
from dedupe.models import FileRecord, MediaType


def _record(path: Path, *, inode: int) -> FileRecord:
    return FileRecord(
        path=str(path),
        size=10,
        mtime=1.0,
        media_type=MediaType.IMAGE,
        extension=".jpg",
        device=2,
        inode=inode,
        mtime_ns=1_000_000_000,
        phash="0" * 16,
    )


def test_cache_rejects_replaced_inode(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "hashes.sqlite3")
    original = _record(tmp_path / "photo.jpg", inode=10)
    original.tile_phashes = "0,1,2,3,4"
    cache.store_all([original])

    same = _record(tmp_path / "photo.jpg", inode=10)
    same.phash = None
    replaced = _record(tmp_path / "photo.jpg", inode=11)
    replaced.phash = None

    assert cache.hydrate([same]) == 1
    assert same.phash == "0" * 16
    assert same.tile_phashes == "0,1,2,3,4"
    assert cache.hydrate([replaced]) == 0
    cache.close()


def test_crop_hash_upgrade_and_invalidation(tmp_path: Path) -> None:
    db = tmp_path / "hashes.sqlite3"
    record = _record(tmp_path / "shot.jpg", inode=10)
    record.ctime_ns = 10
    record.border_crop = "0,10,80,90,80,100,,black_bar"
    with closing(HashCache(db)) as cache:
        cache.store_all([record])
        cache._conn.execute("DROP TABLE crop_hashes")
        cache._conn.execute("PRAGMA user_version = 6")
        cache.commit()
    hashes = (0, (1 << 64) - 1)
    with closing(HashCache(db)) as cache:
        assert cache.get(record)["phash"] == record.phash
        batch = cache.load_crop_hashes([record.path])
        assert batch.get(record, "v1", 2) is None
        batch.put(record, "v1", hashes)
        cache.store_crop_hashes(batch)
    with closing(HashCache(db)) as cache:
        batch = cache.load_crop_hashes([record.path])
    assert batch.get(record, "v1", 2) == hashes
    assert batch.get(record, "v2", 2) is None
    assert batch.get(record, "v1", 1) is None
    record.ctime_ns = 11
    assert batch.get(record, "v1", 2) is None
    record.ctime_ns = 10
    record.border_crop = "0,12,80,90,80,100,,black_bar"
    assert batch.get(record, "v1", 2) is None


def test_cache_rejects_changed_ctime_on_same_path_but_allows_posix_rename(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "hashes.sqlite3")
    original = _record(tmp_path / "photo.jpg", inode=10)
    original.ctime_ns = 1_000_000_000
    cache.store_all([original])
    changed = _record(tmp_path / "photo.jpg", inode=10)
    changed.ctime_ns = 2_000_000_000
    changed.phash = None

    assert cache.get(changed) is None
    assert cache.hydrate([changed]) == 0
    assert changed.phash is None
    # On POSIX, os.rename updates ctime_ns while preserving (dev, ino, size, mtime_ns).
    changed.path = str(tmp_path / "renamed.jpg")
    assert cache.get(changed) is not None
    assert cache.hydrate([changed]) == 1
    assert changed.phash == original.phash
    cache.close()


def test_cache_refreshes_rows_without_change_time(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "hashes.sqlite3")
    legacy = _record(tmp_path / "photo.jpg", inode=10)
    cache.store_all([legacy])
    current = _record(tmp_path / "photo.jpg", inode=10)
    current.ctime_ns = 1_000_000_000
    current.phash = None

    assert cache.get(current) is None
    assert cache.hydrate([current]) == 0
    current.phash = "1" * 16
    cache.store_all([current])
    current.phash = None
    assert cache.hydrate([current]) == 1
    assert current.phash == "1" * 16
    cache.close()


def test_file_record_change_time_serialization_is_backward_compatible(tmp_path: Path) -> None:
    original = _record(tmp_path / "photo.jpg", inode=10)
    original.ctime_ns = 123_456_789
    serialized = original.to_dict()

    assert FileRecord.from_dict(serialized).ctime_ns == original.ctime_ns
    serialized.pop("ctime_ns")
    assert FileRecord.from_dict(serialized).ctime_ns is None


def test_cache_reuses_hashes_after_same_filesystem_move(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "hashes.sqlite3")
    original = _record(tmp_path / "before" / "photo.jpg", inode=10)
    original.tile_phashes = "0,1,2,3,4"
    cache.store_all([original])

    moved = _record(tmp_path / "after" / "renamed.jpg", inode=10)
    moved.phash = None

    assert cache.hydrate([moved]) == 1
    assert moved.phash == "0" * 16
    assert moved.tile_phashes == "0,1,2,3,4"
    cache.close()


def test_hydrate_ignores_old_algorithm_at_path_and_reuses_current_identity(tmp_path):
    stale = _record(tmp_path / "photo.jpg", inode=10)
    alias = _record(tmp_path / "renamed.jpg", inode=10)
    alias.phash = "1" * 16
    unrelated = _record(tmp_path / "other.jpg", inode=11)
    with closing(HashCache(tmp_path / "hashes.sqlite3")) as cache:
        cache.store_all([stale, alias, unrelated])
        cache._conn.execute(
            "UPDATE hashes SET algorithm_version = 'obsolete' WHERE path IN (?, ?)",
            (stale.path, unrelated.path),
        )
        stale.phash = unrelated.phash = None

        assert cache.hydrate([stale, unrelated]) == 1
        assert stale.phash == alias.phash
        assert unrelated.phash is None


def test_cache_round_trips_person_decision_without_hashes(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "hashes.sqlite3")
    original = _record(tmp_path / "photo.jpg", inode=10)
    original.phash = None
    original.human_detection_status = "person_detected"
    original.human_detector = "opencv_face_hog"
    original.human_detection_signature = "human-presence-v1|opencv|confidence=0.25"
    original.human_frames_analyzed = 1
    original.human_max_confidence = 1.0
    cache.store_all([original])

    same = _record(tmp_path / "photo.jpg", inode=10)
    same.phash = None

    assert cache.hydrate([same]) == 1
    assert same.human_detection_status == "person_detected"
    assert same.human_detector == "opencv_face_hog"
    assert same.human_detection_signature == original.human_detection_signature
    assert same.human_frames_analyzed == 1
    assert same.human_max_confidence == 1.0
    cache.close()


def test_cache_round_trips_face_count_without_hashes(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "hashes.sqlite3")
    original = _record(tmp_path / "photo.jpg", inode=10)
    original.phash = None
    original.face_count = 3
    original.face_detector = "opencv_yunet"
    original.face_detection_signature = "face-count-v1|opencv_yunet|yunet=abc"
    cache.store_all([original])

    same = _record(tmp_path / "photo.jpg", inode=10)
    same.phash = None

    assert cache.hydrate([same]) == 1
    assert same.face_count == 3
    assert same.face_detector == "opencv_yunet"
    assert same.face_detection_signature == original.face_detection_signature
    cache.close()


def test_cache_round_trips_non_person_coverage_until_file_changes(tmp_path: Path) -> None:
    db_path = tmp_path / "hashes.sqlite3"
    path = tmp_path / "photo.jpg"
    original = _record(path, inode=10)
    original.ctime_ns = 1_000_000_000
    original.phash = None
    original.non_person_coverage = 0.0
    original.non_person_coverage_signature = "coverage-v1"
    with closing(HashCache(db_path)) as cache:
        cache.store_all([original])

    same = _record(path, inode=10)
    same.phash = None
    same.ctime_ns = original.ctime_ns
    changed = _record(path, inode=10)
    changed.ctime_ns = 2_000_000_000
    with closing(HashCache(db_path)) as cache:
        assert cache.hydrate([same, changed]) == 1
        assert same.non_person_coverage == 0.0
        assert same.non_person_coverage_signature == original.non_person_coverage_signature
        assert cache.get(changed) is None
        assert changed.non_person_coverage is None
        assert changed.non_person_coverage_signature is None

        same.non_person_coverage = 73.25
        same.non_person_coverage_signature = "coverage-v2"
        cache.store_all([same])
        fresh = _record(path, inode=10)
        fresh.ctime_ns = original.ctime_ns
        assert cache.hydrate([fresh]) == 1
        assert fresh.non_person_coverage == 73.25
        assert fresh.non_person_coverage_signature == "coverage-v2"


def test_cache_ignores_incomplete_non_person_coverage(tmp_path: Path) -> None:
    unsigned = _record(tmp_path / "unsigned.jpg", inode=10)
    unsigned.phash = None
    unsigned.non_person_coverage = 100.0
    value_missing = _record(tmp_path / "missing.jpg", inode=11)
    value_missing.phash = None
    value_missing.non_person_coverage_signature = "coverage-v1"
    with closing(HashCache(tmp_path / "hashes.sqlite3")) as cache:
        cache.store_all([unsigned, value_missing])
        assert cache.get(unsigned) is None
        assert cache.get(value_missing) is None

        unsigned.phash = value_missing.phash = "1" * 16
        cache.store_all([unsigned, value_missing])
        fresh = [
            _record(tmp_path / "unsigned.jpg", inode=10),
            _record(tmp_path / "missing.jpg", inode=11),
        ]
        assert cache.hydrate(fresh) == 2
        assert all(r.non_person_coverage is None for r in fresh)
        assert all(r.non_person_coverage_signature is None for r in fresh)


def test_legacy_hash_table_gains_non_person_coverage_columns(tmp_path: Path) -> None:
    db_path = tmp_path / "hashes.sqlite3"
    photo = _record(tmp_path / "photo.jpg", inode=10)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("""
            CREATE TABLE hashes (
                path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime REAL NOT NULL,
                algorithm_version TEXT NOT NULL, media_type TEXT, width INTEGER,
                height INTEGER, sha256 TEXT, partial_hash TEXT, phash TEXT, dhash TEXT,
                video_fingerprint TEXT, duration REAL, people_score REAL,
                people_score_signature TEXT
            )
        """)
        conn.execute(
            "INSERT INTO hashes (path, size, mtime, algorithm_version, media_type, "
            "phash, people_score, people_score_signature) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                photo.path, photo.size, photo.mtime, CACHE_ALGORITHM_VERSION,
                "image", "f", 0.7, "people-score-v1",
            ),
        )

    with closing(HashCache(db_path)) as cache:
        assert cache.hydrate([photo]) == 1
        assert photo.phash == "f"
        assert photo.people_score == 0.7
        assert photo.people_score_signature == "people-score-v1"
        row = cache.get(photo)
        assert row is not None
        assert row["non_person_coverage"] is None
        assert row["non_person_coverage_signature"] is None
        photo.non_person_coverage = 100.0
        photo.non_person_coverage_signature = "coverage-v1"
        cache.store_all([photo])

        fresh = _record(tmp_path / "photo.jpg", inode=10)
        assert cache.hydrate([fresh]) == 1
        assert fresh.non_person_coverage == 100.0
        assert fresh.non_person_coverage_signature == "coverage-v1"
        assert fresh.people_score == 0.7


def test_cache_round_trips_distinct_pair_until_a_file_changes(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "hashes.sqlite3")
    left = _record(tmp_path / "left.jpg", inode=10)
    right = _record(tmp_path / "right.jpg", inode=11)

    assert cache.mark_distinct([right, left]) == 1
    assert cache.distinct_pairs([left, right]) == {(left.path, right.path)}

    changed = _record(tmp_path / "right.jpg", inode=11)
    changed.size += 1
    assert cache.distinct_pairs([left, changed]) == set()
    cache.close()


def test_distinct_pair_survives_metadata_only_drift(tmp_path: Path) -> None:
    """A touched / iCloud-redownloaded file (new mtime, inode, device) keeps
    the review as long as its perceptual hashes still match."""
    cache = HashCache(tmp_path / "hashes.sqlite3")
    left = _record(tmp_path / "left.jpg", inode=10)
    right = _record(tmp_path / "right.jpg", inode=11)
    right.dhash = "1" * 16
    cache.mark_distinct([left, right])

    drifted = _record(tmp_path / "right.jpg", inode=99)
    drifted.dhash = "1" * 16
    drifted.device = 7
    drifted.mtime = 2.0
    drifted.mtime_ns = 2_000_000_000

    reviews = cache.distinct_reviews([left, drifted])
    assert reviews.is_distinct(left, drifted)
    # The stat-only snapshot can no longer confirm the drifted file.
    assert cache.distinct_pairs([left, drifted]) == set()
    cache.close()


def test_distinct_pair_dies_with_real_content_change(tmp_path: Path) -> None:
    """Metadata drift plus different perceptual hashes revives the pair."""
    cache = HashCache(tmp_path / "hashes.sqlite3")
    left = _record(tmp_path / "left.jpg", inode=10)
    right = _record(tmp_path / "right.jpg", inode=11)
    cache.mark_distinct([left, right])

    changed = _record(tmp_path / "right.jpg", inode=99)
    changed.mtime = 2.0
    changed.mtime_ns = 2_000_000_000
    changed.phash = "f" * 16

    reviews = cache.distinct_reviews([left, changed])
    assert not reviews.is_distinct(left, changed)
    cache.close()


def test_video_distinct_pair_drifts_on_fingerprint(tmp_path: Path) -> None:
    """Videos use the fingerprint as content identity instead of phash/dhash."""
    def vrec(path: Path, inode: int, fingerprint: str) -> FileRecord:
        return FileRecord(
            path=str(path),
            size=10,
            mtime=1.0,
            media_type=MediaType.VIDEO,
            extension=".mp4",
            device=2,
            inode=inode,
            mtime_ns=1_000_000_000,
            video_fingerprint=fingerprint,
        )

    fingerprint_a = "v3:" + ",".join(["0" * 16] * 8)
    fingerprint_b = "v3:" + ",".join(["1" * 16] * 8)
    cache = HashCache(tmp_path / "hashes.sqlite3")
    cache.mark_distinct(
        [vrec(tmp_path / "a.mp4", 10, fingerprint_a), vrec(tmp_path / "b.mp4", 11, fingerprint_b)]
    )

    drifted = vrec(tmp_path / "b.mp4", 99, fingerprint_b)
    drifted.mtime = 2.0
    drifted.mtime_ns = 2_000_000_000
    left = vrec(tmp_path / "a.mp4", 10, fingerprint_a)
    assert cache.distinct_reviews([left, drifted]).is_distinct(left, drifted)

    recut = vrec(tmp_path / "b.mp4", 99, "v3:" + ",".join(["2" * 16] * 8))
    recut.mtime = 2.0
    recut.mtime_ns = 2_000_000_000
    assert not cache.distinct_reviews([left, recut]).is_distinct(left, recut)
    cache.close()


def test_distinct_pair_follows_a_rename(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "hashes.sqlite3")
    left = _record(tmp_path / "left.jpg", inode=10)
    right = _record(tmp_path / "right.jpg", inode=11)
    cache.mark_distinct([left, right])

    renamed = _record(tmp_path / "renamed.jpg", inode=11)
    reviews = cache.distinct_reviews([left, renamed])
    assert reviews.is_distinct(left, renamed)
    assert cache.distinct_pairs([left, renamed]) == {(left.path, renamed.path)}
    cache.close()


def test_distinct_pair_follows_a_rename_with_metadata_drift(tmp_path: Path) -> None:
    """Renamed AND touched: the inode index finds the file, content confirms."""
    cache = HashCache(tmp_path / "hashes.sqlite3")
    left = _record(tmp_path / "left.jpg", inode=10)
    right = _record(tmp_path / "right.jpg", inode=11)
    cache.mark_distinct([left, right])

    moved = _record(tmp_path / "elsewhere" / "renamed.jpg", inode=11)
    moved.mtime = 2.0
    moved.mtime_ns = 2_000_000_000
    reviews = cache.distinct_reviews([left, moved])
    assert reviews.is_distinct(left, moved)
    assert cache.distinct_pairs([left, moved]) == set()
    cache.close()


def test_unmark_distinct_pair_follows_a_rename(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "hashes.sqlite3")
    left = _record(tmp_path / "left.jpg", inode=10)
    right = _record(tmp_path / "right.jpg", inode=11)
    cache.mark_distinct([left, right])

    renamed = _record(tmp_path / "renamed.jpg", inode=11)
    assert cache.unmark_distinct_pair(left.path, renamed.path, [left, renamed]) == 1
    assert cache.distinct_pairs([left, renamed]) == set()
    cache.close()


def test_legacy_distinct_rows_without_content_stay_stat_only(tmp_path: Path) -> None:
    """Rows written before content identities existed keep the old semantics:
    unchanged files match, drifted files cannot be content-confirmed."""
    cache = HashCache(tmp_path / "hashes.sqlite3")
    left = _record(tmp_path / "left.jpg", inode=10)
    right = _record(tmp_path / "right.jpg", inode=11)
    cache._conn.execute(
        "INSERT INTO distinct_similar_pairs (path_a, identity_a, path_b, identity_b)"
        " VALUES (?, ?, ?, ?)",
        (left.path, HashCache._identity(left), right.path, HashCache._identity(right)),
    )
    cache._conn.commit()

    assert cache.distinct_pairs([left, right]) == {(left.path, right.path)}

    drifted = _record(tmp_path / "right.jpg", inode=11)
    drifted.mtime = 2.0
    drifted.mtime_ns = 2_000_000_000
    assert not cache.distinct_reviews([left, drifted]).is_distinct(left, drifted)
    cache.close()


def test_legacy_distinct_table_gains_content_columns(tmp_path: Path) -> None:
    """A cache file predating the content columns is migrated, not discarded."""
    import sqlite3

    path = tmp_path / "hashes.sqlite3"
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE distinct_similar_pairs ("
        " path_a TEXT NOT NULL, identity_a TEXT NOT NULL,"
        " path_b TEXT NOT NULL, identity_b TEXT NOT NULL,"
        " PRIMARY KEY (path_a, path_b))"
    )
    conn.commit()
    conn.close()

    cache = HashCache(path)
    left = _record(tmp_path / "left.jpg", inode=10)
    right = _record(tmp_path / "right.jpg", inode=11)
    assert cache.mark_distinct([left, right]) == 1
    assert cache.distinct_pairs([left, right]) == {(left.path, right.path)}
    cache.close()


def test_identity_matches_legacy_json_encoding(tmp_path: Path) -> None:
    """Reviewed-distinct rows written by earlier versions must still match."""
    record = _record(tmp_path / "photo.jpg", inode=10)
    record.mtime = 1.5

    legacy = json.dumps(
        [record.size, record.mtime_ns, record.mtime, record.device, record.inode],
        separators=(",", ":"),
    )

    assert HashCache._identity(record) == legacy

    record.mtime_ns = None
    record.device = None
    legacy_missing = json.dumps(
        [record.size, record.mtime_ns, record.mtime, record.device, record.inode],
        separators=(",", ":"),
    )
    assert HashCache._identity(record) == legacy_missing


def test_store_all_batches_writes(tmp_path: Path, monkeypatch) -> None:
    """A scan persists in batched statements, not one round trip per record."""
    cache = HashCache(tmp_path / "hashes.sqlite3")
    batches: list[int] = []
    executes: list[str] = []
    connection = cache._conn

    class CountingConnection:
        def __getattr__(self, name):
            return getattr(connection, name)

        def executemany(self, sql, rows):
            rows = list(rows)
            batches.append(len(rows))
            return connection.executemany(sql, rows)

        def execute(self, sql, *args):
            executes.append(sql)
            return connection.execute(sql, *args)

    monkeypatch.setattr(cache, "_conn", CountingConnection())

    records = []
    for index in range(2500):
        record = _record(tmp_path / f"photo{index}.jpg", inode=index)
        record.tile_phashes = "t2:0,1,2,3,4"
        records.append(record)
    # A record with nothing worth caching stays out of the batch.
    skipped = _record(tmp_path / "empty.jpg", inode=99999)
    skipped.phash = None
    records.append(skipped)

    cache.store_all(records)

    assert batches == [1000, 1000, 500]
    assert not any("INSERT INTO hashes" in sql for sql in executes)
    stored = connection.execute("SELECT COUNT(*) FROM hashes").fetchone()[0]
    assert stored == 2500

    reloaded = _record(tmp_path / "photo7.jpg", inode=7)
    reloaded.phash = None
    assert cache.hydrate([reloaded]) == 1
    assert reloaded.phash == "0" * 16
    assert reloaded.tile_phashes == "t2:0,1,2,3,4"
    cache.close()


def test_hydrate_batches_reads(tmp_path: Path, monkeypatch) -> None:
    """Hydration uses chunked IN queries, not one round trip per record."""
    cache = HashCache(tmp_path / "hashes.sqlite3")
    records = []
    for index in range(1000):
        record = _record(tmp_path / f"photo{index}.jpg", inode=index)
        record.tile_phashes = "t2:0,1,2,3,4"
        records.append(record)
    cache.store_all(records)

    selects: list[str] = []
    connection = cache._conn

    class CountingConnection:
        def __getattr__(self, name):
            return getattr(connection, name)

        def execute(self, sql, *args):
            if sql.lstrip().upper().startswith("SELECT"):
                selects.append(sql)
            return connection.execute(sql, *args)

    monkeypatch.setattr(cache, "_conn", CountingConnection())

    fresh = []
    for index in range(1000):
        record = _record(tmp_path / f"photo{index}.jpg", inode=index)
        record.phash = None
        record.tile_phashes = None
        fresh.append(record)

    assert cache.hydrate(fresh) == 1000
    assert all(record.tile_phashes == "t2:0,1,2,3,4" for record in fresh)
    # 1000 paths / 400 per batch = 3 path queries; no misses, so no fallback.
    assert len(selects) == 3
    cache.close()


def test_hydrate_batches_identity_fallback(tmp_path: Path, monkeypatch) -> None:
    """Renamed files reuse hashes via one batched device/inode query pass."""
    cache = HashCache(tmp_path / "hashes.sqlite3")
    originals = []
    for index in range(20):
        original = _record(tmp_path / "before" / f"photo{index}.jpg", inode=index)
        original.tile_phashes = "t2:0,1,2,3,4"
        originals.append(original)
    cache.store_all(originals)

    selects: list[str] = []
    connection = cache._conn

    class CountingConnection:
        def __getattr__(self, name):
            return getattr(connection, name)

        def execute(self, sql, *args):
            if sql.lstrip().upper().startswith("SELECT"):
                selects.append(sql)
            return connection.execute(sql, *args)

    monkeypatch.setattr(cache, "_conn", CountingConnection())

    moved = []
    for index in range(20):
        record = _record(tmp_path / "after" / f"renamed{index}.jpg", inode=index)
        record.phash = None
        record.tile_phashes = None
        moved.append(record)

    assert cache.hydrate(moved) == 20
    assert all(record.phash == "0" * 16 for record in moved)
    # 1 path batch (misses) + 1 identity fallback batch.
    assert len(selects) == 2
    cache.close()


def test_cache_round_trips_orientation_hashes(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "hashes.sqlite3")
    original = _record(tmp_path / "photo.jpg", inode=10)
    original.orientation_phashes = "o1:" + ",".join(["0" * 16] * 7)
    cache.store_all([original])

    same = _record(tmp_path / "photo.jpg", inode=10)
    assert cache.hydrate([same]) == 1
    assert same.orientation_phashes == original.orientation_phashes
    cache.close()


def test_cache_drops_animation_hashes_stored_for_a_jpeg(tmp_path: Path) -> None:
    # Multi-picture JPEGs were once hashed as two-frame animations.
    cache = HashCache(tmp_path / "hashes.sqlite3")
    stale = _record(tmp_path / "phone.jpg", inode=10)
    stale.dhash = "1" * 16
    stale.tile_phashes = "t3:" + ",".join(["0" * 16] * 10)
    still = _record(tmp_path / "still.jpg", inode=11)
    still.dhash = "1" * 16
    still.tile_phashes = "t3:" + ",".join(["0" * 16] * 5)
    gif = _record(tmp_path / "loop.gif", inode=12)
    gif.extension = ".gif"
    gif.media_type = MediaType.GIF
    gif.dhash = "1" * 16
    gif.tile_phashes = stale.tile_phashes
    cache.store_all([stale, still, gif])

    fresh = [_record(tmp_path / name, inode=inode) for name, inode in
             (("phone.jpg", 10), ("still.jpg", 11), ("loop.gif", 12))]
    fresh[2].extension, fresh[2].media_type = ".gif", MediaType.GIF
    for record in fresh:
        record.phash = None
    cache.hydrate(fresh)

    assert (fresh[0].phash, fresh[0].dhash, fresh[0].tile_phashes) == (None, None, None)
    assert fresh[1].tile_phashes == still.tile_phashes and fresh[1].phash == "0" * 16
    assert fresh[2].tile_phashes == gif.tile_phashes
    cache.close()


def test_distinct_content_identity_follows_recomputed_hashes(tmp_path: Path) -> None:
    """A decision recorded under older hashes is carried to the current ones."""
    cache = HashCache(tmp_path / "hashes.sqlite3")
    left = _record(tmp_path / "left.jpg", inode=10)
    right = _record(tmp_path / "right.jpg", inode=11)
    cache.mark_distinct([left, right])

    # Same files, hashed by a newer pipeline.
    rehashed = _record(tmp_path / "right.jpg", inode=11)
    rehashed.phash = "a" * 16
    assert cache.backfill_distinct_content([left, rehashed]) == 1
    assert cache.backfill_distinct_content([left, rehashed]) == 0

    # The refreshed identity now survives metadata drift of the rehashed file.
    drifted = _record(tmp_path / "right.jpg", inode=99)
    drifted.phash = "a" * 16
    drifted.mtime_ns = 2_000_000_000
    assert cache.distinct_reviews([left, drifted]).is_distinct(left, drifted)
    cache.close()


def test_distinct_content_identity_is_not_refreshed_for_a_changed_file(tmp_path: Path) -> None:
    """New hashes on a file whose stat identity moved are a change, not an upgrade."""
    cache = HashCache(tmp_path / "hashes.sqlite3")
    left = _record(tmp_path / "left.jpg", inode=10)
    right = _record(tmp_path / "right.jpg", inode=11)
    cache.mark_distinct([left, right])

    changed = _record(tmp_path / "right.jpg", inode=99)
    changed.phash = "a" * 16
    changed.mtime_ns = 2_000_000_000

    assert cache.backfill_distinct_content([left, changed]) == 0
    assert not cache.distinct_reviews([left, changed]).is_distinct(left, changed)
    cache.close()


def test_cache_user_version_synchronous_normal_and_skips_ddl_on_reopen(tmp_path: Path) -> None:
    from dedupe.cache import CACHE_SCHEMA_VERSION

    db_path = tmp_path / "hashes.sqlite3"
    cache = HashCache(db_path)
    user_version = cache._conn.execute("PRAGMA user_version").fetchone()[0]
    sync_mode = cache._conn.execute("PRAGMA synchronous").fetchone()[0]
    temp_store = cache._conn.execute("PRAGMA temp_store").fetchone()[0]
    cache_size = cache._conn.execute("PRAGMA cache_size").fetchone()[0]
    assert user_version == CACHE_SCHEMA_VERSION
    assert sync_mode == 1  # PRAGMA synchronous=NORMAL
    assert temp_store == 2  # PRAGMA temp_store=MEMORY
    assert cache_size == -32000
    indexes = {
        row[0]
        for row in cache._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'"
        ).fetchall()
    }
    assert "distinct_similar_pairs_path_b_idx" in indexes
    cache.close()

    # Re-opening with matching user_version must not require a schema migration transaction.
    with closing(sqlite3.connect(db_path)) as check:
        assert check.execute("PRAGMA user_version").fetchone()[0] == CACHE_SCHEMA_VERSION
    reopened = HashCache(db_path)
    assert reopened._conn.in_transaction is False
    reopened.close()


def test_cache_persists_extended_metadata_columns(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "hashes.sqlite3")
    rec = _record(tmp_path / "clip.mp4", inode=42)
    rec.media_type = MediaType.VIDEO
    rec.extension = ".mp4"
    rec.male_face_count = 2
    rec.female_face_count = 1
    rec.face_count = 3
    rec.capture_metadata = True
    rec.sharpness = 87.5
    rec.video_codec = "hevc"
    rec.video_bitrate = 4_500_000
    rec.has_audio = True
    cache.store_all([rec])
    cache.close()

    fresh = _record(tmp_path / "clip.mp4", inode=42)
    fresh.media_type = MediaType.VIDEO
    fresh.extension = ".mp4"
    fresh.phash = None
    reopened = HashCache(tmp_path / "hashes.sqlite3")
    assert reopened.hydrate([fresh]) == 1
    assert fresh.male_face_count == 2
    assert fresh.female_face_count == 1
    assert fresh.face_count == 3
    assert fresh.capture_metadata is True
    assert fresh.sharpness == 87.5
    assert fresh.video_codec == "hevc"
    assert fresh.video_bitrate == 4_500_000
    assert fresh.has_audio is True
    reopened.close()


def test_cache_dirty_tracking_and_coalesce_preserves_concurrent_fields(tmp_path: Path) -> None:
    db_path = tmp_path / "hashes.sqlite3"
    seed = _record(tmp_path / "photo.jpg", inode=55)
    seed.sha256 = "abc123"
    seed.people_score = 0.85
    seed.people_score_signature = "people-v1"
    seed.face_count = 2
    seed.male_face_count = 1
    seed.female_face_count = 1
    seed.face_detection_signature = "yunet-v1"
    writer = HashCache(db_path)
    writer.store_all([seed])
    writer.close()

    reader = HashCache(db_path)
    hydrated = _record(tmp_path / "photo.jpg", inode=55)
    hydrated.phash = None
    assert reader.hydrate([hydrated]) == 1
    before_changes = reader._conn.total_changes
    # Unchanged hydrated record must not rewrite rows in SQLite.
    reader.store_all([hydrated])
    assert reader._conn.total_changes == before_changes

    # Simulate a partial direct update without prior hydrate that omits people_score/faces:
    # COALESCE must keep concurrent non-null metadata when identity matches.
    partial = _record(tmp_path / "photo.jpg", inode=55)
    partial.sharpness = 99.0
    updater = HashCache(db_path)
    updater.store_all([partial])
    updater.close()

    check = _record(tmp_path / "photo.jpg", inode=55)
    check.phash = None
    assert reader.hydrate([check]) == 1
    assert check.sharpness == 99.0
    assert check.people_score == 0.85
    assert check.face_count == 2
    assert check.male_face_count == 1
    assert check.female_face_count == 1
    reader.close()


def test_cache_content_cache_shares_analysis_across_copies(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "hashes.sqlite3")
    orig = _record(tmp_path / "orig.jpg", inode=10)
    orig.sha256 = "same-sha"
    orig.width, orig.height = 800, 600
    orig.dhash = "1" * 16
    orig.tile_phashes = "a,b,c"
    orig.border_crop = "c:10,20,780,560"
    orig.border_signature = "black-borders-v9"
    orig.people_score = 0.75
    orig.people_score_signature = "people-v1"
    orig.face_count = 1
    orig.male_face_count = 1
    orig.female_face_count = 0
    orig.face_detection_signature = "yunet-v1"
    orig.capture_metadata = True
    orig.sharpness = 42.0
    cache.store_all([orig])

    dup = _record(tmp_path / "sub" / "copy.jpg", inode=99)
    dup.sha256 = "same-sha"
    dup.phash = None
    assert cache.hydrate([dup]) == 1
    assert dup.phash == orig.phash
    assert dup.border_crop == orig.border_crop
    assert dup.people_score == 0.75
    assert dup.face_count == 1
    assert dup.capture_metadata is True
    assert dup.sharpness == 42.0
    cache.close()


def test_cache_recorded_pairs_among_batches_over_500_paths(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "hashes.sqlite3")
    recs = [_record(tmp_path / f"img_{i:04d}.jpg", inode=100 + i) for i in range(550)]
    cache.mark_distinct([recs[0], recs[520]])
    cache.mark_distinct([recs[510], recs[540]])

    pairs = cache.recorded_pairs_among([r.path for r in recs])
    expected = {
        tuple(sorted((recs[0].path, recs[520].path))),
        tuple(sorted((recs[510].path, recs[540].path))),
    }
    assert pairs == expected
    cache.close()


def test_cache_suspend_reopen_preserves_dirty_tracking_and_batches_mark_distinct(
    tmp_path: Path, monkeypatch
) -> None:
    db_path = tmp_path / "hashes.sqlite3"
    seed = _record(tmp_path / "photo.jpg", inode=77)
    seed.sha256 = "deadbeef"
    cache = HashCache(db_path)
    cache.store_all([seed])
    cache.close()

    # Hydrate, suspend (closing SQLite connection), then reopen and store unchanged.
    session_cache = HashCache(db_path)
    fresh = _record(tmp_path / "photo.jpg", inode=77)
    fresh.phash = None
    assert session_cache.hydrate([fresh]) == 1
    session_cache.suspend()
    assert session_cache._closed is True
    session_cache.reopen()
    assert session_cache._closed is False
    before_changes = session_cache._conn.total_changes
    session_cache.store_all([fresh])
    assert session_cache._conn.total_changes == before_changes

    # mark_distinct uses executemany rather than per-pair execute.
    calls: list[int] = []
    real_conn = session_cache._conn

    class WrapConn:
        def __getattr__(self, name):
            return getattr(real_conn, name)

        def executemany(self, sql, rows):
            rows = list(rows)
            calls.append(len(rows))
            return real_conn.executemany(sql, rows)

    monkeypatch.setattr(session_cache, "_conn", WrapConn())
    recs = [_record(tmp_path / f"d_{i}.jpg", inode=200 + i) for i in range(5)]
    assert session_cache.mark_distinct(recs) == 10
    assert calls == [10]
    session_cache.close()


def test_cache_round_trips_and_migrates_video_aux_fields(tmp_path: Path) -> None:
    from dedupe.cache import CACHE_SCHEMA_VERSION, share_exact_sibling_analysis

    db_path = tmp_path / "v4.sqlite3"
    # Build a v4 cache without the 3 new video aux columns on hashes & content_cache.
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            """
            CREATE TABLE hashes (
                path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime REAL NOT NULL,
                mtime_ns INTEGER, ctime_ns INTEGER, device INTEGER, inode INTEGER,
                algorithm_version TEXT NOT NULL DEFAULT '', media_type TEXT,
                width INTEGER, height INTEGER, sha256 TEXT, partial_hash TEXT,
                phash TEXT, dhash TEXT, tile_phashes TEXT, orientation_phashes TEXT,
                video_fingerprint TEXT, duration REAL, human_detection_status TEXT,
                human_detector TEXT, human_detection_signature TEXT,
                human_frames_analyzed INTEGER, human_max_confidence REAL,
                face_count INTEGER, male_face_count INTEGER, female_face_count INTEGER,
                face_detector TEXT, face_detection_signature TEXT, people_score REAL,
                people_score_signature TEXT, non_person_coverage REAL,
                non_person_coverage_signature TEXT, border_crop TEXT,
                border_signature TEXT, border_crop_conservative TEXT,
                border_crop_aggressive TEXT, border_levels_signature TEXT,
                capture_metadata INTEGER, sharpness REAL, video_codec TEXT,
                video_bitrate INTEGER, has_audio INTEGER
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE content_cache (
                size INTEGER NOT NULL, sha256 TEXT NOT NULL,
                algorithm_version TEXT NOT NULL DEFAULT '', media_type TEXT,
                width INTEGER, height INTEGER, partial_hash TEXT, phash TEXT,
                dhash TEXT, tile_phashes TEXT, orientation_phashes TEXT,
                video_fingerprint TEXT, duration REAL, human_detection_status TEXT,
                human_detector TEXT, human_detection_signature TEXT,
                human_frames_analyzed INTEGER, human_max_confidence REAL,
                face_count INTEGER, male_face_count INTEGER, female_face_count INTEGER,
                face_detector TEXT, face_detection_signature TEXT, people_score REAL,
                people_score_signature TEXT, non_person_coverage REAL,
                non_person_coverage_signature TEXT, border_crop TEXT,
                border_signature TEXT, border_crop_conservative TEXT,
                border_crop_aggressive TEXT, border_levels_signature TEXT,
                capture_metadata INTEGER, sharpness REAL, video_codec TEXT,
                video_bitrate INTEGER, has_audio INTEGER,
                PRIMARY KEY (size, sha256)
            )
            """
        )
        conn.execute(
            "INSERT INTO hashes (path, size, mtime, device, inode, algorithm_version, "
            "media_type, video_fingerprint, duration) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(tmp_path / "existing.mp4"),
                500,
                1.0,
                2,
                50,
                CACHE_ALGORITHM_VERSION,
                "video",
                "v3:" + ",".join(["a" * 16] * 8),
                12.0,
            ),
        )
        conn.execute("PRAGMA user_version = 4")

    with closing(HashCache(db_path)) as cache:
        assert cache._conn.execute("PRAGMA user_version").fetchone()[0] == CACHE_SCHEMA_VERSION
        existing = FileRecord(
            path=str(tmp_path / "existing.mp4"),
            size=500,
            mtime=1.0,
            media_type=MediaType.VIDEO,
            extension=".mp4",
            device=2,
            inode=50,
        )
        assert cache.hydrate([existing]) == 1
        assert existing.video_fingerprint == "v3:" + ",".join(["a" * 16] * 8)
        assert existing.video_flipped_fingerprint is None

        # Persist all 3 new video aux fields + sha256
        vid = FileRecord(
            path=str(tmp_path / "clip.mp4"),
            size=900,
            mtime=2.0,
            media_type=MediaType.VIDEO,
            extension=".mp4",
            device=2,
            inode=51,
            sha256="vid-sha-1",
            width=1280,
            height=720,
            duration=8.5,
            video_fingerprint="v3:" + ",".join(["1" * 16] * 8),
            video_flipped_fingerprint=[f"{i:016x}" for i in range(8)],
            video_informative=True,
            video_chroma="chroma-v1:120,130,140",
        )
        cache.store_all([vid])

        # Hydrate via path (raw tuple fast path)
        fresh = FileRecord(
            path=vid.path,
            size=900,
            mtime=2.0,
            media_type=MediaType.VIDEO,
            extension=".mp4",
            device=2,
            inode=51,
        )
        assert cache.hydrate([fresh]) == 1
        assert fresh.video_flipped_fingerprint == vid.video_flipped_fingerprint
        assert fresh.video_informative is True
        assert fresh.video_chroma == "chroma-v1:120,130,140"

        # Content-cache sharing across copies
        copy_rec = FileRecord(
            path=str(tmp_path / "copy.mp4"),
            size=900,
            mtime=3.0,
            media_type=MediaType.VIDEO,
            extension=".mp4",
            device=2,
            inode=52,
            sha256="vid-sha-1",
        )
        assert cache.hydrate([copy_rec]) == 1
        assert copy_rec.video_flipped_fingerprint == vid.video_flipped_fingerprint
        assert copy_rec.video_informative is True
        assert copy_rec.video_chroma == "chroma-v1:120,130,140"

        # Exact sibling in-memory sharing
        sib = FileRecord(
            path=str(tmp_path / "sib.mp4"),
            size=900,
            mtime=4.0,
            media_type=MediaType.VIDEO,
            extension=".mp4",
            sha256="vid-sha-1",
        )
        assert share_exact_sibling_analysis([vid, sib]) == 1
        assert sib.video_flipped_fingerprint == vid.video_flipped_fingerprint
        assert sib.video_informative is True
        assert sib.video_chroma == "chroma-v1:120,130,140"

        # Updating video_fingerprint to a new value clears stale aux fields in both tables
        fresh.video_fingerprint = "v3:" + ",".join(["2" * 16] * 8)
        fresh.video_flipped_fingerprint = None
        fresh.video_informative = None
        fresh.video_chroma = None
        cache.store_all([fresh])
        reloaded = FileRecord(
            path=vid.path,
            size=900,
            mtime=2.0,
            media_type=MediaType.VIDEO,
            extension=".mp4",
            device=2,
            inode=51,
        )
        assert cache.hydrate([reloaded]) == 1
        assert reloaded.video_fingerprint == "v3:" + ",".join(["2" * 16] * 8)
        assert reloaded.video_flipped_fingerprint is None
        assert reloaded.video_informative is None
        assert reloaded.video_chroma is None

        # Clearing video_fingerprint to None clears all 3 aux fields in hashes
        solo = FileRecord(
            path=str(tmp_path / "solo.mp4"),
            size=700,
            mtime=5.0,
            media_type=MediaType.VIDEO,
            extension=".mp4",
            device=2,
            inode=53,
            width=640,
            height=480,
            video_fingerprint="v3:" + ",".join(["3" * 16] * 8),
            video_flipped_fingerprint=[f"{i:016x}" for i in range(8)],
            video_informative=False,
            video_chroma="chroma-v1:1,2,3",
        )
        cache.store_all([solo])
        solo.video_fingerprint = None
        cache.store_all([solo])
        reloaded_solo = FileRecord(
            path=solo.path,
            size=700,
            mtime=5.0,
            media_type=MediaType.VIDEO,
            extension=".mp4",
            device=2,
            inode=53,
        )
        assert cache.hydrate([reloaded_solo]) == 1
        assert reloaded_solo.video_fingerprint is None
        assert reloaded_solo.video_flipped_fingerprint is None
        assert reloaded_solo.video_informative is None
        assert reloaded_solo.video_chroma is None


def test_hydrate_empty_cache_short_circuits_without_queries(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "empty.sqlite3")
    traced: list[str] = []
    cache._conn.set_trace_callback(traced.append)
    recs = [_record(tmp_path / f"img_{i}.jpg", inode=i) for i in range(50)]
    for r in recs:
        r.phash = None
    assert cache._known_empty is True
    assert cache.hydrate(recs) == 0
    assert traced == []
    cache._conn.set_trace_callback(None)
    cache.close()


def test_image_pair_verdicts_and_pixel_digests_round_trip(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "pairs.sqlite3")
    try:
        assert cache.load_image_pair_verdicts(["/a.jpg", "/b.jpg"]) == {}
        assert cache.load_file_pixel_digests(["/a.jpg"]) == {}

        cache.store_image_pair_verdicts(
            [("/a.jpg", "/b.jpg", "sig-a", "sig-b", "params-v1", 1)]
        )
        cache.store_file_pixel_digests(
            [("/a.jpg", "sig-a", "bs-hash", None), ("/a.jpg", "sig-a", None, "px-hash")]
        )
        cache.close()

        reopened = HashCache(tmp_path / "pairs.sqlite3")
        try:
            verdicts = reopened.load_image_pair_verdicts(["/a.jpg", "/b.jpg"])
            assert verdicts == {("/a.jpg", "/b.jpg"): ("sig-a", "sig-b", "params-v1", True)}
            paths = ["/a.jpg", "/b.jpg", "/c.jpg"]
            assert reopened.load_image_pair_verdicts(paths, arrivals={"/b.jpg"}) == verdicts
            assert reopened.load_image_pair_verdicts(paths, arrivals={"/a.jpg"}) == verdicts
            assert reopened.load_image_pair_verdicts(paths, arrivals={"/c.jpg"}) == {}
            digests = reopened.load_file_pixel_digests(["/a.jpg"])
            assert digests == {"/a.jpg": ("sig-a", "bs-hash", "px-hash")}
        finally:
            reopened.close()
    finally:
        cache.close()
