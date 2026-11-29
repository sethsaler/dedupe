"""Semantic look-alikes: EmbeddingGemma 2 image embeddings through DigUp's helper.

DigUp (https://github.com/ARahim3/DigUp) ships ``digup worker``, a llama.cpp
build of Google DeepMind's EmbeddingGemma 2 that speaks JSON lines on
stdin/stdout. Dedupe drives that helper instead of bundling a model runtime:
no new Python dependencies, and the model files DigUp already downloaded
(~865 MB) are reused.

Perceptual hashes only see pixels that line up. Embeddings see what a picture
*shows*, so this layer catches crops, flips, grayscale or filtered edits,
recompressed screenshots, and burst shots that the hash matchers miss. In
measurements on real photos, edits of one image scored 0.90-0.99 cosine and
unrelated photos 0.51-0.69, so the default threshold sits at 0.88.

Protocol (see DigUp's ``worker/digup_worker.py``)::

    -> {"id": 1, "op": "image", "inputs": ["/tmp/a.jpg"], "budget": 140}
    <- {"id": 1, "ok": true, "dim": 768, "count": 1,
        "vectors": "<base64 float32 LE>", "errors": [null]}
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import selectors
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import zlib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Self

from .cache import HashCache, default_cache_path
from .edited_copy import (
    MIRRORED_ORIENTATIONS,
    aligned_image_copy_orientation,
    edited_copy_verdict,
    is_aligned_image_copy,
)
from .grouping import cluster_around_best
from .models import FileRecord, MediaType
from .parallel import map_parallel

if TYPE_CHECKING:
    from .cache import DistinctReviews

_ORIG_IS_ALIGNED_IMAGE_COPY = is_aligned_image_copy

# Same subject or shoot: groups for the Sets review.
DEFAULT_THRESHOLD = 0.88
# Near-duplicates for the Similar review, when local image verification agrees too.
DEFAULT_DUPLICATE_THRESHOLD = 0.92
# Vision tokens per image. 140 separated edits from unrelated photos as well
# as 280 did, at roughly half the cost.
DEFAULT_BUDGET = 140
# Longest side of the JPEG handed to the helper. The model resizes to its own
# token budget anyway; this keeps HEIC/WebP/GIF decoding on our side, where
# Pillow (with pillow-heif) reads every format the scanner accepts.
PREPARE_MAX_SIDE = 896
PREPARE_VERSION = "p1"
REQUEST_BATCH = 16
SIMILARITY_BLOCK = 512
SEMANTIC_MEDIA_TYPES = (MediaType.IMAGE, MediaType.GIF)
ERROR_SEMANTIC_FAILED = "semantic embedding failed"
HELPER_ENV = "DEDUPE_DIGUP_HELPER"
STARTUP_TIMEOUT = 180.0
REQUEST_TIMEOUT = 120.0
MAX_REPLY_BYTES = 8 * 1024 * 1024
# The helper is GPU-bound: one decode thread keeps up with it, a second covers
# slow HEIC and very large files. More would only take CPU from other stages.
PREPARE_WORKERS = 2
# Threads verifying look-alike candidates against the image evidence.
VERIFY_WORKERS = 3
# Bound each verification task so a large burst cluster cannot strand one worker.
VERIFY_RUN_MAX_PAIRS = 32
# macOS: start the helper under the darwin background policy. Its GPU and CPU
# work then yields to the apps in use and runs at a lower power state. On an
# M3 Max that embeds ~1.5x slower (120 vs 80 ms per image), but cooler.
TASKPOLICY = "/usr/sbin/taskpolicy"
# Under macOS thermal pressure, idle after each batch for this multiple of the
# batch's own time (at least THERMAL_PAUSE_MIN seconds) so the GPU can cool.
THERMAL_PAUSE_MIN = 2.0
THERMAL_PAUSE_FACTOR = {1: 1.0, 2: 3.0}
THERMAL_PAUSE_FACTOR_MAX = 6.0

ProgressCb = Callable[[str, int, int], None]


def _worker_command(helper: str, background: bool = True) -> list[str]:
    if background and sys.platform == "darwin" and os.access(TASKPOLICY, os.X_OK):
        # taskpolicy applies the policy, then execs the helper in place, so
        # the Popen pid and process group stay the helper's own.
        return [TASKPOLICY, "-b", helper, "worker"]
    return [helper, "worker"]


_thermal_token: int | None = None


def thermal_pressure() -> int:
    """macOS thermal pressure level: 0 nominal, 1 moderate, 2 heavy, 3+ critical.

    Read from the ``com.apple.system.thermalpressurelevel`` notification state,
    the level behind ``NSProcessInfo.thermalState``. 0 off macOS or when the
    level cannot be read.
    """
    global _thermal_token
    if sys.platform != "darwin":
        return 0
    try:
        import ctypes

        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        if _thermal_token is None:
            token = ctypes.c_int()
            if lib.notify_register_check(
                b"com.apple.system.thermalpressurelevel", ctypes.byref(token)
            ):
                return 0
            _thermal_token = token.value
        state = ctypes.c_uint64()
        if lib.notify_get_state(ctypes.c_int(_thermal_token), ctypes.byref(state)):
            return 0
        return int(state.value)
    except Exception:
        return 0


def thermal_pause_seconds(level: int, batch_seconds: float) -> float:
    if level <= 0:
        return 0.0
    factor = THERMAL_PAUSE_FACTOR.get(level, THERMAL_PAUSE_FACTOR_MAX)
    return max(THERMAL_PAUSE_MIN, batch_seconds) * factor


def find_digup_helper() -> str | None:
    """Path of DigUp's ``digup`` helper, or None when DigUp isn't installed."""
    override = os.environ.get(HELPER_ENV)
    if override:
        return override if os.access(override, os.X_OK) else None
    candidates = [
        Path("/Applications/DigUp.app/Contents/Helpers/digup"),
        Path.home() / "Applications/DigUp.app/Contents/Helpers/digup",
    ]
    for candidate in candidates:
        if os.access(candidate, os.X_OK):
            return str(candidate)
    return shutil.which("digup")


def semantic_available() -> bool:
    return find_digup_helper() is not None


class EmbeddingWorker:
    """One ``digup worker`` process; closes (and frees the model) on exit."""

    def __init__(
        self, helper: str | None = None, *,
        cancelled: Callable[[], bool] | None = None,
        startup_timeout: float | None = None,
        request_timeout: float | None = None,
        background: bool = True,
    ) -> None:
        self._cancelled = cancelled
        self._request_timeout = REQUEST_TIMEOUT if request_timeout is None else request_timeout
        self._buffer = bytearray()
        if cancelled and cancelled():
            raise InterruptedError("scan cancelled")
        helper = helper or find_digup_helper()
        if helper is None:
            raise RuntimeError(
                "DigUp is not installed; get it from https://github.com/ARahim3/DigUp "
                f"or point {HELPER_ENV} at its digup helper"
            )
        # llama.cpp logs freely to stderr; discard it so the pipe never fills.
        self._process = subprocess.Popen(
            _worker_command(helper, background),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            start_new_session=True,
        )
        self._next_id = 0
        try:
            ready = self._read_message(
                STARTUP_TIMEOUT if startup_timeout is None else startup_timeout
            )
            if not ready.get("ready"):
                raise RuntimeError(f"DigUp worker failed to start: {ready.get('error')}")
        except BaseException:
            self.close(force=True)
            raise
        self.info: dict = ready.get("info") or {}
        self.dim = int(self.info.get("dim") or 768)

    @property
    def signature(self) -> str:
        """What a cached vector depends on: model revision, runtime, budget, prep."""
        return "|".join(
            (
                str(self.info.get("model", "")),
                str(self.info.get("revision", ""))[:12],
                str(self.info.get("runtime", "")),
                str(self.info.get("dtype", "")),
                f"b{DEFAULT_BUDGET}",
                PREPARE_VERSION,
            )
        )

    def _read_message(self, timeout: float | None = None) -> dict:
        assert self._process.stdout is not None
        deadline = time.monotonic() + (self._request_timeout if timeout is None else timeout)
        with selectors.DefaultSelector() as selector:
            selector.register(self._process.stdout, selectors.EVENT_READ)
            while True:
                if self._cancelled and self._cancelled():
                    raise InterruptedError("scan cancelled")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("DigUp stopped responding; retry the deep scan to continue")
                if b"\n" in self._buffer:
                    line, _, rest = self._buffer.partition(b"\n")
                    self._buffer = bytearray(rest)
                    if line.lstrip().startswith(b"{"):
                        reply = json.loads(line)
                        if not isinstance(reply, dict):
                            raise RuntimeError("DigUp returned an invalid reply")
                        return reply
                    continue
                if not selector.select(min(0.05, remaining)):
                    continue
                chunk = os.read(self._process.stdout.fileno(), 65536)
                if not chunk:
                    raise RuntimeError("DigUp worker exited unexpectedly; retry the deep scan")
                self._buffer.extend(chunk)
                if len(self._buffer) > MAX_REPLY_BYTES:
                    raise RuntimeError("DigUp returned an oversized reply")

    def embed_images(
        self, paths: list[str], budget: int = DEFAULT_BUDGET
    ) -> tuple[list[bytes | None], list[str | None]]:
        """Float32 vectors (raw bytes) for each path; None and a message on failure."""
        import numpy as np

        assert self._process.stdin is not None
        self._next_id += 1
        request = {"id": self._next_id, "op": "image", "inputs": paths, "budget": budget}
        try:
            self._process.stdin.write((json.dumps(request) + "\n").encode("utf-8"))
            self._process.stdin.flush()
            reply = self._read_message()
        except BaseException:
            self.close(force=True)
            raise
        if reply.get("id") != self._next_id:
            raise RuntimeError("DigUp returned a reply for a different request")
        if not reply.get("ok"):
            raise RuntimeError(f"DigUp worker: {reply.get('error')}")
        dim = int(reply.get("dim") or self.dim)
        matrix = np.frombuffer(base64.b64decode(reply["vectors"]), dtype="<f4")
        matrix = matrix.reshape(int(reply["count"]), dim)
        errors = list(reply.get("errors") or [None] * len(paths))
        if len(matrix) != len(paths) or len(errors) != len(paths) or not np.isfinite(matrix).all():
            raise RuntimeError("DigUp returned invalid embedding vectors")
        vectors: list[bytes | None] = []
        for row, error in zip(matrix, errors, strict=True):
            vectors.append(None if error else row.astype("<f4").tobytes())
        return vectors, errors

    def close(self, *, force: bool = False) -> None:
        process = self._process
        if process.poll() is None:
            try:
                if force:
                    raise TimeoutError
                assert process.stdin is not None
                process.stdin.write(b'{"id": 0, "op": "quit"}\n')
                process.stdin.flush()
                process.wait(timeout=0.5)
            except Exception:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                stream.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


class EmbeddingCache:
    """Vectors keyed by file identity and model signature, in the hash cache file.

    Uses its own connection so the semantic stage can run on a scan-stage
    thread (sqlite connections are bound to the thread that opened them).
    """

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else default_cache_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), timeout=30.0)
        try:
            mode_row = self._conn.execute("PRAGMA journal_mode").fetchone()
            mode = str(mode_row[0]).lower() if mode_row else ""
            if mode not in ("wal", "memory"):
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.execute("PRAGMA temp_store=MEMORY")
            self._conn.execute("PRAGMA cache_size=-32000")
        except sqlite3.DatabaseError:
            pass
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS semantic_embeddings (
                path TEXT PRIMARY KEY,
                identity TEXT NOT NULL,
                signature TEXT NOT NULL,
                vector BLOB NOT NULL
            )
            """
        )
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS semantic_content_embeddings (
                content_hash TEXT NOT NULL,
                signature TEXT NOT NULL,
                vector BLOB NOT NULL,
                PRIMARY KEY (content_hash, signature)
            )"""
        )
        self._conn.execute(
            """CREATE INDEX IF NOT EXISTS semantic_content_embeddings_sig_idx
            ON semantic_content_embeddings (signature)"""
        )
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS semantic_helper_signatures (
                helper TEXT PRIMARY KEY,
                signature TEXT NOT NULL
            )"""
        )
        self._digests: dict[str, str] = {}
        self._identities: dict[str, str] = {}
        self._conn.commit()

    @staticmethod
    def _identity(record: FileRecord) -> str:
        # Include live change time even for callers with a stale or serialized
        # record so same-size/mtime in-place edits never reuse stale vectors.
        stat = os.stat(record.path)
        identity = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        return f"v2|{HashCache._identity(record)}|{identity}"

    @staticmethod
    def _digest(record: FileRecord, cancelled: Callable[[], bool] | None = None) -> str:
        digest = hashlib.sha256()
        with open(record.path, "rb") as source:
            while chunk := source.read(1024 * 1024):
                if cancelled and cancelled():
                    raise InterruptedError("scan cancelled")
                digest.update(chunk)
        return digest.hexdigest()

    def get_many(
        self, records: list[FileRecord], signature: str,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, bytes]:
        found: dict[str, bytes] = {}
        by_path = {record.path: record for record in records}
        for record in records:
            if cancelled and cancelled():
                raise InterruptedError("scan cancelled")
            try:
                self._identities[record.path] = self._identity(record)
            except OSError:
                pass  # The preparation pass reports unreadable files individually.
        paths = list(by_path)
        for start in range(0, len(paths), 400):
            chunk = paths[start : start + 400]
            rows = self._conn.execute(
                "SELECT path, identity, signature, vector FROM semantic_embeddings "
                f"WHERE path IN ({','.join('?' * len(chunk))})",
                chunk,
            ).fetchall()
            for path, identity, row_signature, vector in rows:
                if row_signature == signature and identity == self._identities.get(path):
                    found[path] = bytes(vector)
        misses = [record for record in records if record.path not in found]
        if misses:
            has_content = (
                self._conn.execute(
                    "SELECT 1 FROM semantic_content_embeddings WHERE signature = ? LIMIT 1",
                    (signature,),
                ).fetchone()
                is not None
            )
            if has_content:
                miss_by_digest: dict[str, list[FileRecord]] = {}
                for record in misses:
                    try:
                        had_sha = bool(record.sha256)
                        digest = record.sha256 or self._digest(record, cancelled)
                        if not had_sha and self._identity(record) != self._identities.get(
                            record.path
                        ):
                            continue
                        self._digests[record.path] = digest
                        miss_by_digest.setdefault(digest, []).append(record)
                    except OSError:
                        continue
                digests = list(miss_by_digest)
                renamed: list[tuple[FileRecord, bytes]] = []
                for start in range(0, len(digests), 400):
                    chunk = digests[start : start + 400]
                    rows = self._conn.execute(
                        "SELECT content_hash, vector FROM semantic_content_embeddings "
                        f"WHERE signature = ? AND content_hash IN ({','.join('?' * len(chunk))})",
                        [signature, *chunk],
                    ).fetchall()
                    for content_hash, raw_vec in rows:
                        vec_bytes = bytes(raw_vec)
                        for record in miss_by_digest[content_hash]:
                            found[record.path] = vec_bytes
                            renamed.append((record, vec_bytes))
                if renamed:
                    self.put_many(renamed, signature, cancelled=cancelled)
        return found

    def put_many(
        self,
        items: list[tuple[FileRecord, bytes]],
        signature: str,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        emb_rows: list[tuple[str, str, str, bytes]] = []
        content_rows: list[tuple[str, str, bytes]] = []
        for record, vector in items:
            if cancelled and cancelled():
                raise InterruptedError("scan cancelled")
            try:
                identity = self._identity(record)
                if record.path in self._identities and identity != self._identities[record.path]:
                    continue
                known_digest = self._digests.get(record.path) or record.sha256
                if known_digest:
                    digest = known_digest
                else:
                    digest = self._digest(record, cancelled)
                    if identity != self._identity(record):
                        continue
                    self._digests[record.path] = digest
            except OSError:
                continue
            emb_rows.append((record.path, identity, signature, vector))
            content_rows.append((digest, signature, vector))
        if emb_rows:
            self._conn.executemany(
                "INSERT OR REPLACE INTO semantic_embeddings (path, identity, signature, vector) "
                "VALUES (?, ?, ?, ?)",
                emb_rows,
            )
            self._conn.executemany(
                "INSERT OR REPLACE INTO semantic_content_embeddings "
                "(content_hash, signature, vector) VALUES (?, ?, ?)",
                content_rows,
            )
            self._conn.commit()

    def helper_signature(self, helper: str) -> str | None:
        """The model signature this exact helper binary reported last time."""
        row = self._conn.execute(
            "SELECT signature FROM semantic_helper_signatures WHERE helper = ?", (helper,)
        ).fetchone()
        return row[0] if row else None

    def remember_helper_signature(self, helper: str, signature: str) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO semantic_helper_signatures VALUES (?, ?)", (helper, signature)
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()


def _helper_identity(helper: str) -> str | None:
    """Path and file identity of the helper binary (an app update changes it)."""
    try:
        real = os.path.realpath(helper)
        stat = os.stat(real)
    except OSError:
        return None
    return f"{real}|{stat.st_size}|{stat.st_mtime_ns}"


def prepare_image(path: str, out_dir: str) -> str:
    """Return an upright RGB JPEG path <= PREPARE_MAX_SIDE for the helper.

    Upright single-frame RGB JPEGs already within ``PREPARE_MAX_SIDE`` are
    passed through directly (callers must only unlink paths inside ``out_dir``).
    """
    from PIL import Image, ImageOps

    from .media_details import ensure_heif_registered

    ensure_heif_registered()
    with Image.open(path) as img:
        img.seek(0)
        orientation = img.getexif().get(274, 1)
        is_upright = orientation in (None, 1)
        if (
            img.format == "JPEG"
            and img.mode == "RGB"
            and is_upright
            and max(img.size) <= PREPARE_MAX_SIDE
            and getattr(img, "n_frames", 1) == 1
        ):
            # Verify the JPEG decodes cleanly before passing the original path.
            img.load()
            return path
        try:
            img.draft("RGB", (PREPARE_MAX_SIDE, PREPARE_MAX_SIDE))
        except Exception:
            pass
        # Downscale BEFORE exif_transpose to avoid allocating a full-res
        # transposed RGB copy on large non-JPEG sources (thumbnail's square
        # max-side bound is invariant under 90/270-degree rotations).
        if max(img.size) > PREPARE_MAX_SIDE:
            img.thumbnail((PREPARE_MAX_SIDE, PREPARE_MAX_SIDE))
        frame = img if is_upright else ImageOps.exif_transpose(img)
        if frame.mode != "RGB":
            frame = frame.convert("RGB")
        else:
            frame.load()
    handle, target = tempfile.mkstemp(suffix=".jpg", dir=out_dir)
    os.close(handle)
    frame.save(target, "JPEG", quality=90)
    return target


class _WorkerStartupError(RuntimeError):
    """Raised when restarting the embedding helper fails completely."""


MAX_CONSECUTIVE_WORKER_FAILURES = 3


def embed_records(
    records: list[FileRecord],
    *,
    use_cache: bool = True,
    cache_path: str | Path | None = None,
    workers: int = 4,
    progress: ProgressCb | None = None,
    cancelled: Callable[[], bool] | None = None,
    helper: str | None = None,
    background: bool = True,
) -> tuple[dict[str, bytes], list[str]]:
    """Embed images and GIFs (first frame). Returns vectors by path and errors.

    ``background`` runs the helper under the macOS background policy (cooler,
    ~1.5x slower); thermal-pressure pauses apply either way.
    """
    candidates = [r for r in records if r.media_type in SEMANTIC_MEDIA_TYPES]
    vectors: dict[str, bytes] = {}
    errors: list[str] = []
    if len(candidates) < 2:
        return vectors, errors

    def check_cancelled() -> None:
        if cancelled and cancelled():
            raise InterruptedError("scan cancelled")

    total = len(candidates)
    cache = EmbeddingCache(cache_path) if use_cache else None
    try:
        # Starting the helper loads the ~865 MB model onto the GPU. When the
        # same helper binary already embedded every file, the signature it
        # reported then finds them all and the helper never starts.
        helper = helper or find_digup_helper()
        helper_key = _helper_identity(helper) if helper else None
        remembered = (
            cache.helper_signature(helper_key) if cache is not None and helper_key else None
        )
        if remembered:
            vectors.update(cache.get_many(candidates, remembered, cancelled))
            if len(vectors) == total:
                if progress:
                    progress("semantic-embed", total, total)
                return vectors, errors
        worker_box: list[EmbeddingWorker | None] = [
            EmbeddingWorker(helper, cancelled=cancelled, background=background)
        ]
        try:
            assert worker_box[0] is not None
            signature = worker_box[0].signature
            if cache is not None:
                if helper_key:
                    cache.remember_helper_signature(helper_key, signature)
                if signature != remembered:
                    # The model changed under an unchanged binary path/size/
                    # mtime, or nothing was remembered: look up afresh.
                    vectors.clear()
                    vectors.update(cache.get_many(candidates, signature, cancelled))
            pending = [r for r in candidates if r.path not in vectors]
            done = total - len(pending)
            if progress:
                progress("semantic-embed", done, total)
            with (
                tempfile.TemporaryDirectory(prefix="dedupe-semantic-") as tmp,
                ThreadPoolExecutor(max_workers=max(1, workers)) as pool,
            ):

                def prepare(record: FileRecord) -> str | None:
                    check_cancelled()
                    try:
                        return prepare_image(record.path, tmp)
                    except Exception as exc:
                        message = f"{ERROR_SEMANTIC_FAILED}: {record.path}: {exc}"
                        errors.append(message[:300])
                        return None

                def ensure_worker() -> EmbeddingWorker:
                    if worker_box[0] is None:
                        try:
                            worker_box[0] = EmbeddingWorker(
                                helper, cancelled=cancelled, background=background
                            )
                        except InterruptedError:
                            raise
                        except Exception as exc:
                            raise _WorkerStartupError(str(exc)) from exc
                    return worker_box[0]

                def embed_with_isolation(
                    items: list[tuple[FileRecord, str]],
                    fresh_out: list[tuple[FileRecord, bytes]],
                ) -> None:
                    """Embed ``items``, bisecting on worker failure to isolate poison items."""
                    nonlocal consecutive_failures
                    if not items:
                        return
                    if consecutive_failures >= MAX_CONSECUTIVE_WORKER_FAILURES:
                        raise _WorkerStartupError("worker failed repeatedly")
                    active = ensure_worker()
                    try:
                        rows, row_errors = active.embed_images([p for _r, p in items])
                    except InterruptedError:
                        raise
                    except (RuntimeError, OSError, ValueError) as exc:
                        if worker_box[0] is not None:
                            worker_box[0].close(force=True)
                            worker_box[0] = None
                        if len(items) == 1:
                            rec, _prepared = items[0]
                            consecutive_failures += 1
                            errors.append(
                                f"{ERROR_SEMANTIC_FAILED}: {rec.path}: {exc}"[:300]
                            )
                            return
                        mid = len(items) // 2
                        try:
                            ensure_worker()
                            embed_with_isolation(items[:mid], fresh_out)
                            embed_with_isolation(items[mid:], fresh_out)
                        except _WorkerStartupError as abort_exc:
                            remaining = [
                                r
                                for r, _p in items
                                if r.path not in vectors
                                and not any(e.startswith(f"{ERROR_SEMANTIC_FAILED}: {r.path}:") for e in errors)
                            ]
                            errors.extend(
                                f"{ERROR_SEMANTIC_FAILED}: {r.path}: {abort_exc}"[:300]
                                for r in remaining
                            )
                            raise
                        return
                    any_ok = False
                    for (record, _prepared_path), row, error in zip(
                        items, rows, row_errors, strict=True
                    ):
                        if row is None:
                            errors.append(
                                f"{ERROR_SEMANTIC_FAILED}: {record.path}: {error}"[:300]
                            )
                            continue
                        any_ok = True
                        vectors[record.path] = row
                        fresh_out.append((record, row))
                    if any_ok:
                        consecutive_failures = 0

                starts = range(0, len(pending), REQUEST_BATCH)

                def submit(start: int) -> list:
                    return [pool.submit(prepare, r) for r in pending[start : start + REQUEST_BATCH]]

                # Decode the next batch while the helper embeds this one, so
                # the GPU never waits on Pillow.
                upcoming = submit(0) if pending else []
                consecutive_failures = 0
                try:
                    for start in starts:
                        check_cancelled()
                        batch = pending[start : start + REQUEST_BATCH]
                        prepared = [future.result() for future in upcoming]
                        following = start + REQUEST_BATCH
                        upcoming = submit(following) if following < len(pending) else []
                        ready = [(r, p) for r, p in zip(batch, prepared, strict=True) if p]
                        batch_started = time.monotonic()
                        if ready:
                            fresh: list[tuple[FileRecord, bytes]] = []
                            try:
                                embed_with_isolation(ready, fresh)
                                if fresh and cache is not None:
                                    cache.put_many(fresh, signature, cancelled=cancelled)
                            except _WorkerStartupError as exc:
                                # Errors for ready items not yet recorded are added if missing.
                                seen_err = {
                                    e.split(": ", 2)[1]
                                    for e in errors
                                    if e.count(": ") >= 2
                                }
                                for r, _p in ready:
                                    if r.path not in vectors and r.path not in seen_err:
                                        errors.append(
                                            f"{ERROR_SEMANTIC_FAILED}: {r.path}: {exc}"[:300]
                                        )
                                errors.extend(
                                    f"{ERROR_SEMANTIC_FAILED}: {r.path}: {exc}"[:300]
                                    for r in pending[start + len(batch) :]
                                )
                                break
                            finally:
                                tmp_dir = os.path.abspath(tmp)
                                for _rec, prepared_path in ready:
                                    # Never unlink original files passed through without re-encoding.
                                    if os.path.dirname(os.path.abspath(prepared_path)) != tmp_dir:
                                        continue
                                    try:
                                        os.unlink(prepared_path)
                                    except OSError:
                                        pass
                            if consecutive_failures >= MAX_CONSECUTIVE_WORKER_FAILURES:
                                remaining_records = pending[start + len(batch) :]
                                errors.extend(
                                    f"{ERROR_SEMANTIC_FAILED}: {r.path}: worker failed repeatedly"[:300]
                                    for r in remaining_records
                                )
                                break
                        done += len(batch)
                        if progress:
                            progress("semantic-embed", done, total)
                        if ready and done < total:
                            _cool_down(
                                time.monotonic() - batch_started, done, total,
                                progress, check_cancelled,
                            )
                except BaseException:
                    for future in upcoming:
                        future.cancel()
                    raise
        finally:
            if worker_box[0] is not None:
                worker_box[0].close()
    finally:
        if cache is not None:
            cache.close()
    return vectors, errors


def _cool_down(
    batch_seconds: float, done: int, total: int,
    progress: ProgressCb | None, check_cancelled: Callable[[], None],
) -> None:
    """Under macOS thermal pressure, idle after a batch so the GPU can cool.

    One pause per batch is a duty cycle (50% at moderate pressure, 25% at
    heavy), so embedding still advances on a Mac that never returns to
    nominal.
    """
    pause = thermal_pause_seconds(thermal_pressure(), batch_seconds)
    if not pause:
        return
    if progress:
        progress("semantic-embed-cooling", done, total)
    deadline = time.monotonic() + pause
    while (remaining := deadline - time.monotonic()) > 0:
        check_cancelled()
        time.sleep(min(0.25, remaining))
    if progress:
        progress("semantic-embed", done, total)


def semantic_neighbors(
    vectors: dict[str, bytes],
    threshold: float = DEFAULT_THRESHOLD,
    *,
    same_set: dict[str, int] | None = None,
    progress: ProgressCb | None = None,
    cancelled: Callable[[], bool] | None = None,
    use_cache: bool = False,
    cache_path: str | Path | None = None,
) -> tuple[dict[str, set[str]], dict[tuple[str, str], float]]:
    """All pairs at or above ``threshold`` cosine, as adjacency plus pair scores.

    ``same_set`` maps paths to an exact-duplicate set id: byte-identical copies
    embed identically and are already handled by the exact layer, so pairs
    inside one set are skipped.
    """
    import numpy as np

    paths = sorted(vectors)
    adjacency: dict[str, set[str]] = {}
    scores: dict[tuple[str, str], float] = {}
    if len(paths) < 2:
        return adjacency, scores
    # Content keys make the comparison snapshot independent of file paths,
    # renames, exact-copy suppression, and the model that produced the bytes.
    paths_by_key: dict[str, list[str]] = {}
    by_key: dict[str, bytes] = {}
    for path in paths:
        key = hashlib.sha256(vectors[path]).hexdigest()
        by_key[key] = vectors[path]
        paths_by_key.setdefault(key, []).append(path)
    keys = sorted(by_key)
    matrix = np.stack([np.frombuffer(by_key[key], dtype="<f4") for key in keys])
    if not np.isfinite(matrix).all():
        raise ValueError("semantic embeddings contain invalid numbers; retry the deep scan")
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    matrix = matrix / np.maximum(norms, 1e-12)
    sets = same_set or {}
    cache = NeighborCache(cache_path) if use_cache else None
    try:
        known, cached_scores = cache.load(threshold, keys) if cache else (set(), {})
        current = set(keys)
        key_scores = {
            pair: score for pair, score in cached_scores.items()
            if pair[0] in current and pair[1] in current
        }
        pending = [i for i, key in enumerate(keys) if key not in known]
        pending_set = set(pending)
        for start in range(0, len(pending), SIMILARITY_BLOCK):
            if cancelled and cancelled():
                raise InterruptedError("scan cancelled")
            indexes = pending[start : start + SIMILARITY_BLOCK]
            # Prior new-vector blocks have already compared these rows.
            # Keep every old vector, but omit those completed new blocks.
            columns = [i for i in range(len(keys)) if i not in pending_set or i >= indexes[0]]
            block = _cosine_block(matrix[indexes], matrix[columns])
            rows, cols = np.nonzero(block >= threshold)
            for row, local_col in zip(rows.tolist(), cols.tolist(), strict=True):
                col = columns[local_col]
                i = indexes[row]
                if col == i or (col in pending_set and col < i):
                    continue
                a, b = sorted((keys[i], keys[col]))
                key_scores[(a, b)] = float(block[row, local_col])
            if progress:
                progress("semantic-cluster", min(len(pending), start + len(indexes)), len(pending))
        if cancelled and cancelled():
            raise InterruptedError("scan cancelled")
        if cache:
            cache.save(keys, key_scores, threshold)

        def add_pair(a: str, b: str, score: float) -> None:
            if a in sets and sets.get(b) == sets[a]:
                return
            a, b = sorted((a, b))
            adjacency.setdefault(a, set()).add(b)
            adjacency.setdefault(b, set()).add(a)
            scores[(a, b)] = score

        for (left, right), score in key_scores.items():
            if cancelled and cancelled():
                raise InterruptedError("scan cancelled")
            for a in paths_by_key[left]:
                for b in paths_by_key[right]:
                    add_pair(a, b, score)
        # Equal vector bytes can belong to different media. Compare their
        # diagonal once rather than omitting new copies of a cached vector.
        for index, key in enumerate(keys):
            siblings = paths_by_key[key]
            score = float(matrix[index] @ matrix[index])
            if len(siblings) > 1 and score >= threshold:
                for i, a in enumerate(siblings):
                    for b in siblings[i + 1:]:
                        add_pair(a, b, score)
        if progress:
            progress("semantic-cluster", len(paths), len(paths))
    finally:
        if cache:
            cache.close()
    return adjacency, scores


def _cosine_block(rows, matrix):
    """One bounded matrix operation, kept separate for comparison-work metrics."""
    return rows @ matrix.T


class NeighborCache:
    """Atomic sparse snapshots of compared vector corpora, keyed by corpus hash.

    Missing edges mean below the saved threshold. An added/changed vector is
    compared with every current vector; unchanged pairs reuse those results.
    Lowering the threshold recomputes every pair. Removing or renaming paths
    cannot change coverage because the snapshot is keyed by vector content.
    Large graphs (>250k edges) are compressed in binary chunks so caching never
    silently drops out.
    """

    MAX_SNAPSHOTS = 16
    EDGE_CHUNK_SIZE = 100_000

    def __init__(self, path: str | Path | None = None) -> None:
        target = Path(path) if path else default_cache_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(target), timeout=30.0)
        try:
            mode_row = self._conn.execute("PRAGMA journal_mode").fetchone()
            mode = str(mode_row[0]).lower() if mode_row else ""
            if mode not in ("wal", "memory"):
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.execute("PRAGMA temp_store=MEMORY")
            self._conn.execute("PRAGMA cache_size=-32000")
        except sqlite3.DatabaseError:
            pass
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS semantic_neighbor_snapshots ("
            "corpus_hash TEXT PRIMARY KEY, "
            "threshold REAL NOT NULL, "
            "keys_blob BLOB NOT NULL, "
            "edge_count INTEGER NOT NULL, "
            "updated_at REAL NOT NULL)"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS semantic_neighbor_chunks ("
            "corpus_hash TEXT NOT NULL, "
            "chunk_idx INTEGER NOT NULL, "
            "edges_blob BLOB NOT NULL, "
            "PRIMARY KEY (corpus_hash, chunk_idx))"
        )
        self._conn.commit()

    @staticmethod
    def _corpus_hash(keys: list[str]) -> str:
        hasher = hashlib.sha256()
        for key in keys:
            hasher.update(key.encode("ascii"))
            hasher.update(b"\0")
        return hasher.hexdigest()

    def load(
        self, threshold: float, keys: list[str] | None = None
    ) -> tuple[set[str], dict[tuple[str, str], float]]:
        import numpy as np

        current_set = set(keys) if keys is not None else None
        chosen_row = None
        chosen_keys: list[str] | None = None

        if keys is not None:
            corpus_hash = self._corpus_hash(keys)
            exact = self._conn.execute(
                "SELECT corpus_hash, keys_blob FROM semantic_neighbor_snapshots "
                "WHERE corpus_hash = ? AND threshold <= ?",
                (corpus_hash, threshold),
            ).fetchone()
            if exact:
                try:
                    chosen_keys = json.loads(zlib.decompress(exact[1]).decode("utf-8"))
                    chosen_row = exact[0]
                except (ValueError, zlib.error, UnicodeDecodeError):
                    chosen_keys = None

        if chosen_row is None:
            rows = self._conn.execute(
                "SELECT corpus_hash, keys_blob FROM semantic_neighbor_snapshots "
                "WHERE threshold <= ? ORDER BY updated_at DESC",
                (threshold,),
            ).fetchall()
            best_overlap = -1
            for row_hash, keys_blob in rows:
                try:
                    snap_keys = json.loads(zlib.decompress(keys_blob).decode("utf-8"))
                except (ValueError, zlib.error, UnicodeDecodeError):
                    continue
                if current_set is None:
                    chosen_row = row_hash
                    chosen_keys = snap_keys
                    break
                overlap = len(current_set.intersection(snap_keys))
                if overlap > best_overlap:
                    best_overlap = overlap
                    chosen_row = row_hash
                    chosen_keys = snap_keys

        if chosen_row is None or chosen_keys is None:
            return set(), {}

        edges: dict[tuple[str, str], float] = {}
        edge_dtype = np.dtype([("a", "<u4"), ("b", "<u4"), ("score", "<f8")])
        try:
            chunk_rows = self._conn.execute(
                "SELECT edges_blob FROM semantic_neighbor_chunks "
                "WHERE corpus_hash = ? ORDER BY chunk_idx",
                (chosen_row,),
            ).fetchall()
            for (blob,) in chunk_rows:
                raw = zlib.decompress(blob)
                if not raw:
                    continue
                arr = np.frombuffer(raw, dtype=edge_dtype)
                keep = arr["score"] >= threshold
                if current_set is not None:
                    # Filter chunk edges before dict construction when possible.
                    for idx_a, idx_b, score in zip(
                        arr["a"][keep].tolist(),
                        arr["b"][keep].tolist(),
                        arr["score"][keep].tolist(),
                        strict=True,
                    ):
                        ka, kb = chosen_keys[idx_a], chosen_keys[idx_b]
                        if ka in current_set and kb in current_set:
                            edges[(ka, kb)] = float(score)
                else:
                    for idx_a, idx_b, score in zip(
                        arr["a"][keep].tolist(),
                        arr["b"][keep].tolist(),
                        arr["score"][keep].tolist(),
                        strict=True,
                    ):
                        edges[(chosen_keys[idx_a], chosen_keys[idx_b])] = float(score)
            return set(chosen_keys), edges
        except (ValueError, TypeError, KeyError, IndexError, zlib.error):
            return set(), {}

    def save(self, keys: list[str], scores: dict[tuple[str, str], float], threshold: float) -> None:
        import numpy as np

        corpus_hash = self._corpus_hash(keys)
        keys_blob = zlib.compress(json.dumps(keys, separators=(",", ":")).encode("utf-8"), level=6)
        index = {key: i for i, key in enumerate(keys)}
        edge_dtype = np.dtype([("a", "<u4"), ("b", "<u4"), ("score", "<f8")])
        items = list(scores.items())

        self._conn.execute(
            "DELETE FROM semantic_neighbor_chunks WHERE corpus_hash = ?",
            (corpus_hash,),
        )
        for chunk_idx, start in enumerate(range(0, len(items), self.EDGE_CHUNK_SIZE)):
            part = items[start : start + self.EDGE_CHUNK_SIZE]
            arr = np.empty(len(part), dtype=edge_dtype)
            arr["a"] = [index[a] for (a, _b), _score in part]
            arr["b"] = [index[b] for (_a, b), _score in part]
            arr["score"] = [score for _pair, score in part]
            edges_blob = zlib.compress(arr.tobytes(), level=6)
            self._conn.execute(
                "INSERT INTO semantic_neighbor_chunks (corpus_hash, chunk_idx, edges_blob) "
                "VALUES (?, ?, ?)",
                (corpus_hash, chunk_idx, edges_blob),
            )
        self._conn.execute(
            "INSERT OR REPLACE INTO semantic_neighbor_snapshots "
            "(corpus_hash, threshold, keys_blob, edge_count, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (corpus_hash, threshold, keys_blob, len(items), time.time()),
        )
        stale = self._conn.execute(
            "SELECT corpus_hash FROM semantic_neighbor_snapshots "
            "ORDER BY updated_at DESC LIMIT -1 OFFSET ?",
            (self.MAX_SNAPSHOTS,),
        ).fetchall()
        for (old_hash,) in stale:
            self._conn.execute(
                "DELETE FROM semantic_neighbor_chunks WHERE corpus_hash = ?", (old_hash,)
            )
            self._conn.execute(
                "DELETE FROM semantic_neighbor_snapshots WHERE corpus_hash = ?", (old_hash,)
            )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()


def pair_score(scores: dict[tuple[str, str], float], a: str, b: str) -> float | None:
    return scores.get((a, b) if a < b else (b, a))


def find_semantic_groups(
    records: list[FileRecord],
    *,
    set_threshold: float = DEFAULT_THRESHOLD,
    duplicate_threshold: float = DEFAULT_DUPLICATE_THRESHOLD,
    distinct: DistinctReviews | None = None,
    exclude_from_duplicates: set[str] | None = None,
    excluded_pairs: set[tuple[str, str]] | None = None,
    exact_path_sets: list[set[str]] | None = None,
    use_cache: bool = True,
    cache_path: str | Path | None = None,
    workers: int = 4,
    progress: ProgressCb | None = None,
    cancelled: Callable[[], bool] | None = None,
    helper: str | None = None,
    judge: Callable[[FileRecord, FileRecord], float | None] | None = None,
    judge_min: float = 0.8,
) -> tuple[
    list[tuple[list[FileRecord], dict[str, float]]],
    list[tuple[list[FileRecord], dict[str, float]]],
    list[str],
]:
    """One embedding pass, two layers: ``(sets, duplicates, errors)``.

    *Sets* group every image at ``set_threshold`` cosine: same subject or
    shoot, for browsing. *Duplicates* keep only pairs at
    ``duplicate_threshold`` whose image detail also agrees after geometric or
    ordinary alignment, and whose files no perceptual Similar group holds
    (``exclude_from_duplicates`` / ``excluded_pairs``). Each entry is
    ``(members, scores)``: the members built around an anchor (first), and each
    other member's cosine with it.

    ``judge`` (Decider) returns P(same picture) for a candidate pair. With one,
    candidates OpenCV cannot confirm still need ordinary local verification.
    The judge can veto those candidates below ``judge_min``; a positive score
    cannot override a local difference or substitute for missing evidence.
    """
    vectors, errors = embed_records(
        records,
        use_cache=use_cache,
        cache_path=cache_path,
        workers=workers,
        progress=progress,
        cancelled=cancelled,
        helper=helper,
    )
    sets, duplicates = group_semantic_vectors(
        records,
        vectors,
        set_threshold=set_threshold,
        duplicate_threshold=duplicate_threshold,
        distinct=distinct,
        exclude_from_duplicates=exclude_from_duplicates,
        excluded_pairs=excluded_pairs,
        exact_path_sets=exact_path_sets,
        use_cache=use_cache,
        cache_path=cache_path,
        progress=progress,
        cancelled=cancelled,
        judge=judge,
        judge_min=judge_min,
    )
    return sets, duplicates, errors


def group_semantic_vectors(
    records: list[FileRecord],
    vectors: dict[str, bytes],
    *,
    set_threshold: float = DEFAULT_THRESHOLD,
    duplicate_threshold: float = DEFAULT_DUPLICATE_THRESHOLD,
    distinct: DistinctReviews | None = None,
    exclude_from_duplicates: set[str] | None = None,
    excluded_pairs: set[tuple[str, str]] | None = None,
    exact_path_sets: list[set[str]] | None = None,
    arrival_paths: set[str] | None = None,
    use_cache: bool = True,
    cache_path: str | Path | None = None,
    progress: ProgressCb | None = None,
    cancelled: Callable[[], bool] | None = None,
    judge: Callable[[FileRecord, FileRecord], float | None] | None = None,
    judge_min: float = 0.8,
    workers: int = VERIFY_WORKERS,
) -> tuple[
    list[tuple[list[FileRecord], dict[str, float]]],
    list[tuple[list[FileRecord], dict[str, float]]],
]:
    """The grouping half of :func:`find_semantic_groups`, from embedded vectors.

    Separate so a scan can embed while the hash stages are still running and
    group once the exact and perceptual groups it defers to exist.
    """
    same_set: dict[str, int] = {}
    for index, paths in enumerate(exact_path_sets or []):
        for path in paths:
            same_set[path] = index
    adjacency, scores = semantic_neighbors(
        vectors,
        min(set_threshold, duplicate_threshold),
        same_set=same_set,
        progress=progress,
        cancelled=cancelled,
        use_cache=use_cache,
        cache_path=cache_path,
    )
    by_path = {r.path: r for r in records}

    def build(adjacent: dict[str, set[str]], reviews) -> list:
        built = []
        members_pool = [by_path[path] for path in adjacent]
        for members in cluster_around_best(members_pool, adjacent, reviews):
            anchor = members[0]
            member_scores = {
                member.path: score
                for member in members[1:]
                if (score := pair_score(scores, anchor.path, member.path)) is not None
            }
            built.append((members, member_scores))
        return built

    def restrict(keep) -> dict[str, set[str]]:
        restricted: dict[str, set[str]] = {}
        for (a, b), score in scores.items():
            if keep(a, b, score):
                restricted.setdefault(a, set()).add(b)
                restricted.setdefault(b, set()).add(a)
        return restricted

    sets = build(restrict(lambda _a, _b, score: score >= set_threshold), None)

    excluded = exclude_from_duplicates or set()
    excluded_edges = {
        (a, b) if a < b else (b, a) for a, b in (excluded_pairs or ())
    }

    def local_verdict(a: str, b: str) -> bool | None:
        """Image evidence alone: True/False, or None when aligned but undecided."""
        if cancelled and cancelled():
            raise InterruptedError("scan cancelled")
        # Broader discovery must establish image correspondence, not just
        # matching subject matter or a similar brightness distribution.
        verdict = edited_copy_verdict(a, b)
        if verdict is not None:
            return verdict
        if is_aligned_image_copy is not _ORIG_IS_ALIGNED_IMAGE_COPY:
            return None if is_aligned_image_copy(a, b) else False
        orientation = aligned_image_copy_orientation(a, b)
        if orientation is None:
            return False
        if orientation in MIRRORED_ORIENTATIONS:
            # Do not let Decider veto mirrored copies already verified locally.
            return True
        return None

    def verify_run(run: list[tuple[str, str]]) -> list[bool | None]:
        return [local_verdict(a, b) for a, b in run]

    candidates = sorted(
        pair for pair, score in scores.items()
        if score >= duplicate_threshold
        and pair[0] not in excluded
        and pair[1] not in excluded
        and pair not in excluded_edges
        and (arrival_paths is None or pair[0] in arrival_paths or pair[1] in arrival_paths)
    )
    # Sorted pairs come in runs that share their first file. A run is verified
    # by one thread, so that file's decoded pixels and features stay in the
    # bounded comparison caches (sorted order alone was ~25% faster than
    # arbitrary order; threads add OpenCV/Pillow work that releases the GIL).
    # Cap each run so huge clusters still distribute across worker threads.
    runs: list[list[tuple[str, str]]] = []
    for pair in candidates:
        if runs and runs[-1][0][0] == pair[0] and len(runs[-1]) < VERIFY_RUN_MAX_PAIRS:
            runs[-1].append(pair)
        else:
            runs.append([pair])

    from .similar_image import clear_image_comparison_cache

    clear_image_comparison_cache()
    try:
        verdicts: dict[tuple[str, str], bool] = dict.fromkeys(scores, False)
        if runs:
            def verify_progress(done: int, run_total: int) -> None:
                if progress:
                    progress("semantic-verify", done, run_total)

            run_results = map_parallel(
                verify_run,
                runs,
                workers=max(1, min(workers, len(runs))),
                backend="thread",
                progress=verify_progress,
                cancelled=cancelled,
            )
            undecided: list[tuple[str, str]] = []
            for run, outcomes in zip(runs, run_results, strict=True):
                for pair, verdict in zip(run, outcomes, strict=True):
                    if verdict is None:
                        undecided.append(pair)
                    else:
                        verdicts[pair] = verdict
            if undecided:
                total_judge = len(undecided)
                for idx, pair in enumerate(undecided, start=1):
                    # Aligned, but only ordinary evidence. Decider runs on this
                    # thread (its verdict cache is a sqlite connection) and may
                    # veto; it can never approve a pair the local checks rejected.
                    verdict = True
                    if judge is not None:
                        if cancelled and cancelled():
                            raise InterruptedError("scan cancelled")
                        probability = judge(by_path[pair[0]], by_path[pair[1]])
                        if probability is not None:
                            verdict = probability >= judge_min
                    verdicts[pair] = verdict
                    if judge is not None and progress:
                        progress("semantic-judge", idx, total_judge)
        duplicates = build(restrict(lambda a, b, _score: verdicts[(a, b)]), distinct)
    finally:
        clear_image_comparison_cache()
    del adjacency
    return sets, duplicates
