"""Look-alike verification with Perplexity's Decider, served by Decider.app.

Decider.app (``ai.perplexity.decider``) runs ``pplx-decider-flash`` — a
Qwen3.5-4B vision model that answers multiple-choice questions in one forward
pass — and serves it on this Mac at ``/v1/decisions``. Dedupe asks it one
question per candidate pair: is the second image a copy of the first?

It is a pairwise judge, not an embedding model, so it cannot find candidates
in a library by itself. EmbeddingGemma (DigUp) still proposes the pairs; the
judge can veto candidates with local image evidence that OpenCV's geometric
check cannot confirm. In
measurements on real photos, crops, grayscale, filters and recompression
scored 0.85-0.99, unrelated photos 0.00, mirrored copies 0.57-0.78, and burst
shots a second or two apart 0.85-0.94: the judge reads near-identical bursts
as the same picture. A positive model score alone therefore cannot put a pair
in Similar; the local image verification must agree.

Protocol::

    -> POST /v1/decisions {"model": "...", "state": [content parts],
          "questions": {"copy": {"type": "choice", "criteria": {...}}}}
    <- {"answers": {"copy": {"choice": "same", "probabilities": {...}}}}
"""

from __future__ import annotations

import base64
import http.client
import io
import json
import os
import queue
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Self

from .cache import HashCache, default_cache_path
from .edited_copy import MIRRORED_ORIENTATIONS, aligned_image_copy_orientation
from .models import FileRecord
from .similar_image import ensure_heif_registered

URL_ENV = "DEDUPE_DECIDER_URL"
DEFAULT_URL = "http://127.0.0.1:8080"
# P(same picture) a pair needs to join Similar.
DEFAULT_MIN_PROBABILITY = 0.8
# Longest side sent to the model. Larger images cost more vision tokens
# without separating edits from other photos any better.
PREPARE_MAX_SIDE = 768
PROMPT_VERSION = "q2"
HEALTH_TIMEOUT = 0.3
MODEL_TIMEOUT = 2.0
REQUEST_TIMEOUT = 120.0
CRITERIA = {
    "same": (
        "The same photograph: one image is a copy of the other, possibly cropped, "
        "mirrored, resized, recompressed, or color/filter edited. Facial expression, "
        "teeth visibility, eyes, pose, and hair position are unchanged"
    ),
    "burst": (
        "The same scene or subject, but a separately taken photo "
        "(different moment, pose, or angle), including tiny changes in a smile, "
        "visible teeth, blinking, head or body position, or strands of hair"
    ),
    "different": "Different scenes or subjects",
}


def decider_url() -> str:
    return (os.environ.get(URL_ENV) or DEFAULT_URL).rstrip("/")


def _get_json(url: str, timeout: float) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.load(response)


def decider_available(url: str | None = None) -> bool:
    """True when Decider.app is serving an image-capable model."""
    try:
        health = _get_json(f"{url or decider_url()}/health", HEALTH_TIMEOUT)
    except (OSError, ValueError):
        return False
    return health.get("status") == "ready" and bool(health.get("images"))


def _model_id(url: str) -> str:
    """The pinned model id (``pplx-decider-flash-v1.2``), not a ``latest`` alias."""
    listing = _get_json(f"{url}/v1/models", MODEL_TIMEOUT)
    ids = [str(item.get("id", "")) for item in listing.get("data") or []]
    pinned = [i for i in ids if "/" not in i and "latest" not in i]
    if not (pinned or ids):
        raise RuntimeError("Decider lists no models")
    return (pinned or ids)[0]


@lru_cache(maxsize=256)
def _image_part_data_url_cached(
    path: str, size: int, mtime_ns: int, ctime_ns: int, ino: int
) -> str:
    del size, mtime_ns, ctime_ns, ino
    from PIL import Image, ImageOps

    ensure_heif_registered()
    with Image.open(path) as img:
        img.seek(0)
        orientation = img.getexif().get(274, 1)
        try:
            img.draft("RGB", (PREPARE_MAX_SIDE, PREPARE_MAX_SIDE))
        except Exception:
            pass
        if max(img.size) > PREPARE_MAX_SIDE:
            img.thumbnail((PREPARE_MAX_SIDE, PREPARE_MAX_SIDE))
        frame = img if orientation in (None, 1) else ImageOps.exif_transpose(img)
        if frame.mode != "RGB":
            frame = frame.convert("RGB")
        else:
            frame.load()
    buffer = io.BytesIO()
    frame.save(buffer, "JPEG", quality=88)
    data = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{data}"


def image_part(path: str) -> dict:
    """An upright first frame as a JPEG data-URL content part (stat-keyed LRU)."""
    st = os.stat(path)
    data_url = _image_part_data_url_cached(
        path, int(st.st_size), int(st.st_mtime_ns), int(st.st_ctime_ns), int(st.st_ino)
    )
    return {"type": "image_url", "image_url": {"url": data_url}}


def _safe_ctime_ns(path: str) -> int | None:
    try:
        return Path(path).stat().st_ctime_ns
    except OSError:
        return None


class VerdictCache:
    """P(same picture) by pair identity and model signature, in the hash cache file."""

    COMMIT_BATCH_SIZE = 16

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
        except sqlite3.DatabaseError:
            pass
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS decider_verdicts (
                pair TEXT PRIMARY KEY,
                identity TEXT NOT NULL,
                signature TEXT NOT NULL,
                probability REAL NOT NULL
            )
            """
        )
        self._conn.commit()
        self._pending_writes = 0

    @staticmethod
    def _key(a: FileRecord, b: FileRecord) -> tuple[str, str]:
        a, b = (a, b) if a.path < b.path else (b, a)
        ctime_a = a.ctime_ns if a.ctime_ns is not None else _safe_ctime_ns(a.path)
        ctime_b = b.ctime_ns if b.ctime_ns is not None else _safe_ctime_ns(b.path)
        return (
            f"{a.path}\0{b.path}",
            f"{HashCache._identity(a)}|{ctime_a}\0{HashCache._identity(b)}|{ctime_b}",
        )

    def get(self, a: FileRecord, b: FileRecord, signature: str) -> float | None:
        pair, identity = self._key(a, b)
        row = self._conn.execute(
            "SELECT identity, signature, probability FROM decider_verdicts WHERE pair = ?",
            (pair,),
        ).fetchone()
        if row and row[0] == identity and row[1] == signature:
            return float(row[2])
        return None

    def put(
        self,
        a: FileRecord,
        b: FileRecord,
        signature: str,
        probability: float,
        *,
        commit: bool = True,
    ) -> None:
        pair, identity = self._key(a, b)
        self._conn.execute(
            "INSERT OR REPLACE INTO decider_verdicts (pair, identity, signature, probability) "
            "VALUES (?, ?, ?, ?)",
            (pair, identity, signature, probability),
        )
        self._pending_writes += 1
        if commit or self._pending_writes >= self.COMMIT_BATCH_SIZE:
            self.flush()

    def flush(self) -> None:
        if self._pending_writes:
            self._conn.commit()
            self._pending_writes = 0

    def close(self) -> None:
        try:
            self.flush()
        finally:
            self._conn.close()


class DeciderJudge:
    """Asks Decider whether two images are one picture; closes its cache on exit.

    Calling the judge returns P(same picture), or None when the pair could not
    be judged. After the server stops answering, every later call returns None
    and ``failure`` says why, so a scan finishes on the fallback checks.
    """

    def __init__(
        self,
        url: str | None = None,
        *,
        use_cache: bool = True,
        cache_path: str | Path | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        self.url = url or decider_url()
        self.cancelled = cancelled
        if not decider_available(self.url):
            raise RuntimeError(f"Decider is not running at {self.url}; open Decider.app")
        self.model = _model_id(self.url)
        self.signature = f"{self.model}|{PROMPT_VERSION}|s{PREPARE_MAX_SIDE}"
        self.cache = VerdictCache(cache_path) if use_cache else None
        self.failure: str | None = None
        self._consecutive_failures = 0
        self.judged = 0
        parsed = urllib.parse.urlsplit(self.url)
        self._scheme = parsed.scheme or "http"
        self._host = parsed.hostname or "127.0.0.1"
        self._port = parsed.port or (443 if self._scheme == "https" else 80)
        base_path = parsed.path.rstrip("/")
        self._decisions_path = f"{base_path}/v1/decisions"
        self._conn: http.client.HTTPConnection | None = None

    def _new_connection(self) -> http.client.HTTPConnection:
        if self._scheme == "https":
            return http.client.HTTPSConnection(
                self._host, self._port, timeout=REQUEST_TIMEOUT
            )
        return http.client.HTTPConnection(
            self._host, self._port, timeout=REQUEST_TIMEOUT
        )

    def _close_connection(self) -> None:
        conn = self._conn
        self._conn = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _ask(self, left: dict, right: dict) -> float:
        body = {
            "model": self.model,
            "state": [
                {"type": "text", "text": "Image 1:"},
                left,
                {"type": "text", "text": "Image 2:"},
                right,
            ],
            "questions": {"copy": {"type": "choice", "criteria": CRITERIA}},
        }
        payload = json.dumps(body).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Connection": "keep-alive",
        }
        # Socket timeout alone is not a total deadline, and a stalled
        # response must not stop the UI's Cancel button from working.
        completed: queue.Queue = queue.Queue(maxsize=1)
        active_conns: list[http.client.HTTPConnection] = []
        active_sockets: list[socket.socket] = []
        aborted = threading.Event()

        def _make_tracked_connection() -> http.client.HTTPConnection:
            if self._scheme == "https":
                class _TrackedHTTPS(http.client.HTTPSConnection):
                    def connect(connection) -> None:
                        super().connect()
                        if connection.sock is not None:
                            active_sockets.append(connection.sock)

                return _TrackedHTTPS(self._host, self._port, timeout=REQUEST_TIMEOUT)

            class _TrackedHTTP(http.client.HTTPConnection):
                def connect(connection) -> None:
                    super().connect()
                    if connection.sock is not None:
                        active_sockets.append(connection.sock)

            return _TrackedHTTP(self._host, self._port, timeout=REQUEST_TIMEOUT)

        def request_reply() -> None:
            conn = self._conn
            reused = conn is not None
            try:
                for attempt in range(2):
                    if conn is None:
                        conn = _make_tracked_connection()
                        reused = False
                    elif conn.sock is not None:
                        active_sockets.append(conn.sock)
                    active_conns.append(conn)
                    try:
                        conn.request("POST", self._decisions_path, body=payload, headers=headers)
                        response = conn.getresponse()
                        raw_body = response.read()
                    except (
                        http.client.RemoteDisconnected,
                        http.client.BadStatusLine,
                        BrokenPipeError,
                        ConnectionResetError,
                    ):
                        try:
                            conn.close()
                        except Exception:
                            pass
                        conn = None
                        self._conn = None
                        if reused and attempt == 0 and not aborted.is_set():
                            continue
                        raise
                    if response.status >= 400:
                        try:
                            message = json.loads(raw_body)["error"]["message"]
                        except Exception:
                            message = f"HTTP {response.status} {response.reason}"
                        if response.will_close:
                            conn.close()
                            conn = None
                        self._conn = conn
                        raise RuntimeError(f"Decider: {message}")
                    reply = json.loads(raw_body)
                    if response.will_close:
                        conn.close()
                        conn = None
                    self._conn = conn
                    completed.put((reply, None))
                    return
            except Exception as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                self._conn = None
                completed.put((None, exc))
            finally:
                if aborted.is_set():
                    self._conn = None
                    for c in active_conns:
                        try:
                            c.close()
                        except Exception:
                            pass

        thread = threading.Thread(target=request_reply, name="dedupe-decider-request", daemon=True)
        thread.start()
        deadline = time.monotonic() + REQUEST_TIMEOUT
        succeeded = False
        try:
            while True:
                if self.cancelled and self.cancelled():
                    raise InterruptedError("scan cancelled")
                if time.monotonic() >= deadline:
                    raise TimeoutError("Decider stopped responding; retry verification")
                try:
                    reply, error = completed.get(timeout=0.05)
                    if error:
                        raise error
                    succeeded = True
                    break
                except queue.Empty:
                    continue
        finally:
            if succeeded:
                thread.join(timeout=0.5)
            else:
                aborted.set()
                if thread.is_alive():
                    for stream in active_sockets[:]:
                        try:
                            stream.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                    for c in active_conns[:]:
                        try:
                            c.close()
                        except Exception:
                            pass
                    thread.join(timeout=0.5)
        return float(reply["answers"]["copy"]["probabilities"]["same"])

    MAX_CONSECUTIVE_ERRORS = 3

    def __call__(
        self, a: FileRecord, b: FileRecord, *, mirrored: bool = False
    ) -> float | None:
        if self.cancelled and self.cancelled():
            raise InterruptedError("scan cancelled")
        if mirrored:
            return None
        if self.failure is not None:
            return None
        if self.cache is not None:
            cached = self.cache.get(a, b, self.signature)
            if cached is not None:
                if (
                    cached < DEFAULT_MIN_PROBABILITY
                    and aligned_image_copy_orientation(a.path, b.path) in MIRRORED_ORIENTATIONS
                ):
                    return None
                return cached
        try:
            left, right = image_part(a.path), image_part(b.path)
        except Exception:
            return None  # unreadable media: this pair only
        try:
            probability = self._ask(left, right)
        except InterruptedError:
            raise
        except TimeoutError as exc:
            self.failure = f"Decider verification stopped: {exc}"
            return None
        except Exception as exc:
            self._consecutive_failures += 1
            if (
                isinstance(exc, OSError) and not decider_available(self.url)
            ) or self._consecutive_failures >= self.MAX_CONSECUTIVE_ERRORS:
                self.failure = f"Decider verification stopped: {exc}"
            return None
        self._consecutive_failures = 0
        self.judged += 1
        if (
            probability < DEFAULT_MIN_PROBABILITY
            and aligned_image_copy_orientation(a.path, b.path) in MIRRORED_ORIENTATIONS
        ):
            # Do not cache a low score or veto a mirrored copy verified locally.
            return None
        if self.cache is not None:
            self.cache.put(a, b, self.signature, probability, commit=False)
        return probability

    def close(self) -> None:
        self._close_connection()
        if self.cache is not None:
            self.cache.close()
            self.cache = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()
