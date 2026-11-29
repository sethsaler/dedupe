"""Decider look-alike verification against a stand-in for Decider.app's server."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from PIL import Image

from dedupe.decider import URL_ENV, DeciderJudge, decider_available
from dedupe.models import FileRecord, MediaType


class FakeDecider:
    """Serves /health, /v1/models and /v1/decisions; answers ``same`` = probability."""

    def __init__(
        self, probability: float = 0.9, images: bool = True, *, stall: bool = False,
    ) -> None:
        self.probability = probability
        self.images = images
        self.requests: list[dict] = []
        self.release = threading.Event()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args) -> None:
                pass

            def _reply(self, payload: dict, status: int = 200) -> None:
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                if self.path == "/health":
                    self._reply({"status": "ready", "images": fake.images})
                elif self.path == "/v1/models":
                    self._reply({"data": [
                        {"id": "perplexity/pplx-decider-flash-v1.2"},
                        {"id": "pplx-decider-flash-v1.2"},
                        {"id": "pplx-decider-flash-latest"},
                    ]})
                else:
                    self._reply({"error": {"message": "Not found"}}, 404)

            def do_POST(self) -> None:
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append(request)
                if stall:
                    self.send_response(200)
                    self.send_header("Content-Length", "1000")
                    self.end_headers()
                    self.wfile.write(b"{")
                    self.wfile.flush()
                    fake.release.wait(10)
                    return
                same = fake.probability
                self._reply({"answers": {"copy": {"type": "choice", "probabilities": {
                    "same": same, "burst": (1 - same) / 2, "different": (1 - same) / 2,
                }}}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake_decider(monkeypatch):
    server = FakeDecider()
    monkeypatch.setenv(URL_ENV, server.url)
    yield server
    server.close()


def _record(path: Path, color: tuple[int, int, int]) -> FileRecord:
    Image.new("RGB", (32, 32), color).save(path)
    stat = path.stat()
    return FileRecord(path=str(path), size=stat.st_size, mtime=stat.st_mtime,
                      media_type=MediaType.IMAGE, extension=path.suffix)


def test_judge_asks_the_pinned_model_about_both_images(
    tmp_path: Path, fake_decider: FakeDecider
) -> None:
    a = _record(tmp_path / "a.png", (200, 20, 20))
    b = _record(tmp_path / "b.png", (20, 200, 20))

    with DeciderJudge(use_cache=False) as judge:
        assert judge(a, b) == pytest.approx(0.9)

    (request,) = fake_decider.requests
    assert request["model"] == "pplx-decider-flash-v1.2"
    images = [part for part in request["state"] if part["type"] == "image_url"]
    assert len(images) == 2
    assert all(p["image_url"]["url"].startswith("data:image/jpeg;base64,") for p in images)
    assert set(request["questions"]["copy"]["criteria"]) == {"same", "burst", "different"}


def test_verdicts_are_cached_until_a_file_changes(
    tmp_path: Path, fake_decider: FakeDecider
) -> None:
    cache = tmp_path / "cache.sqlite3"
    a = _record(tmp_path / "a.png", (200, 20, 20))
    b = _record(tmp_path / "b.png", (20, 200, 20))

    with DeciderJudge(cache_path=cache) as judge:
        judge(a, b)
    with DeciderJudge(cache_path=cache) as judge:
        assert judge(b, a) == pytest.approx(0.9)  # either order hits the cache
    assert len(fake_decider.requests) == 1

    b = _record(tmp_path / "b.png", (20, 20, 200))
    b.mtime += 5
    with DeciderJudge(cache_path=cache) as judge:
        judge(a, b)
    assert len(fake_decider.requests) == 2


def test_prompt_revision_invalidates_old_verdicts(
    tmp_path: Path, fake_decider: FakeDecider
) -> None:
    from dedupe.decider import VerdictCache

    cache_path = tmp_path / "cache.sqlite3"
    a = _record(tmp_path / "a.png", (200, 20, 20))
    b = _record(tmp_path / "b.png", (20, 200, 20))
    cache = VerdictCache(cache_path)
    try:
        cache.put(a, b, "pplx-decider-flash-v1.2|q1|s768", 1.0)
    finally:
        cache.close()
    with DeciderJudge(cache_path=cache_path) as judge:
        assert judge(a, b) == pytest.approx(0.9)
    assert len(fake_decider.requests) == 1


def test_unreadable_media_skips_one_pair_but_a_dead_server_stops_judging(
    tmp_path: Path, fake_decider: FakeDecider
) -> None:
    a = _record(tmp_path / "a.png", (200, 20, 20))
    b = _record(tmp_path / "b.png", (20, 200, 20))
    broken = tmp_path / "broken.png"
    broken.write_bytes(b"not an image")
    bad = FileRecord(path=str(broken), size=12, mtime=0.0,
                     media_type=MediaType.IMAGE, extension=".png")

    with DeciderJudge(use_cache=False) as judge:
        assert judge(a, bad) is None
        assert judge.failure is None
        fake_decider.close()
        assert judge(a, b) is None
        assert judge.failure and judge.failure.startswith("Decider verification stopped")


def test_availability_needs_a_ready_image_model(monkeypatch, tmp_path: Path) -> None:
    text_only = FakeDecider(images=False)
    try:
        assert not decider_available(text_only.url)
    finally:
        text_only.close()
    monkeypatch.setenv(URL_ENV, "http://127.0.0.1:9")
    assert not decider_available()
    with pytest.raises(RuntimeError, match="Decider is not running"):
        DeciderJudge(use_cache=False)


def test_cancel_stops_waiting_for_a_partial_decider_reply(tmp_path: Path) -> None:
    server = FakeDecider(stall=True)
    cancelled = threading.Event()
    timer = threading.Timer(0.2, cancelled.set)
    a = _record(tmp_path / "a.png", (200, 20, 20))
    b = _record(tmp_path / "b.png", (20, 200, 20))
    try:
        with DeciderJudge(server.url, use_cache=False, cancelled=cancelled.is_set) as judge:
            timer.start()
            started = time.monotonic()
            with pytest.raises(InterruptedError, match="scan cancelled"):
                judge(a, b)
            assert time.monotonic() - started < 1
            assert judge.failure is None
            assert not any(t.name == "dedupe-decider-request" for t in threading.enumerate())
    finally:
        timer.cancel()
        server.close()


def test_decider_deadline_falls_back_and_does_not_repeat_the_request(
    tmp_path: Path, monkeypatch,
) -> None:
    from dedupe import decider

    server = FakeDecider(stall=True)
    monkeypatch.setattr(decider, "REQUEST_TIMEOUT", 0.15)
    a = _record(tmp_path / "a.png", (200, 20, 20))
    b = _record(tmp_path / "b.png", (20, 200, 20))
    try:
        with DeciderJudge(server.url, use_cache=False) as judge:
            started = time.monotonic()
            assert judge(a, b) is None
            assert time.monotonic() - started < 1
            assert judge.failure and "stopped" in judge.failure
            assert judge(a, b) is None
            assert len(server.requests) == 1
    finally:
        server.close()


def test_decider_judge_mirrored_kwarg_and_mirrored_orientation_non_veto(
    tmp_path: Path, monkeypatch
) -> None:
    """Mirrored candidates and local mirrored copies are never vetoed by DeciderJudge."""
    from dedupe import decider as dec

    a = _record(tmp_path / "a.jpg", (30, 80, 120))
    b = _record(tmp_path / "b.jpg", (30, 80, 120))

    server = FakeDecider(probability=0.05)
    try:
        with DeciderJudge(url=server.url, cache_path=tmp_path / "cache.db") as judge:
            assert judge(a, b, mirrored=True) is None
            assert len(server.requests) == 0

            monkeypatch.setattr(dec, "aligned_image_copy_orientation", lambda *_a: "FLIP_LEFT_RIGHT")
            assert judge(a, b) is None
            assert len(server.requests) == 1
            # A second call must not hit a poisoned low score in cache.
            monkeypatch.setattr(dec, "aligned_image_copy_orientation", lambda *_a: None)
            assert judge(a, b) == pytest.approx(0.05)
    finally:
        server.close()


def test_verdict_cache_invalidates_on_ctime_ns_change(tmp_path: Path) -> None:
    """Changing ctime_ns with identical size and mtime_ns invalidates VerdictCache."""
    from dedupe.decider import VerdictCache

    p1, p2 = tmp_path / "a.jpg", tmp_path / "b.jpg"
    a1 = _record(p1, (200, 20, 20))
    b = _record(p2, (200, 20, 20))
    a2 = _record(p1, (200, 20, 20))
    a2.ctime_ns = (a1.ctime_ns or 0) + 1

    cache = VerdictCache(tmp_path / "verdicts.sqlite3")
    try:
        cache.put(a1, b, "sig", 0.91)
        assert cache.get(a1, b, "sig") == pytest.approx(0.91)
        assert cache.get(a2, b, "sig") is None
    finally:
        cache.close()


def test_decider_judge_resilient_to_single_transient_http_error(tmp_path: Path) -> None:
    """One or two transient HTTP 500s return None without bricking the judge."""
    post_statuses = [503]

    class FlakyHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args) -> None:
            pass

        def _reply(self, payload: dict, status: int = 200) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == "/health":
                self._reply({"status": "ready", "images": True})
            elif self.path == "/v1/models":
                self._reply({"data": [{"id": "perplexity/pplx-decider-flash-v1.2"}]})

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            status = post_statuses[0]
            if status != 200:
                self._reply({"error": {"message": f"http {status}"}}, status=status)
                return
            self._reply({"answers": {"copy": {"type": "choice", "probabilities": {"same": 0.92}}}})

    server = ThreadingHTTPServer(("127.0.0.1", 0), FlakyHandler)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        a = _record(tmp_path / "a.jpg", (0, 0, 128))
        b = _record(tmp_path / "b.jpg", (0, 0, 128))
        c = _record(tmp_path / "c.jpg", (0, 128, 128))
        d = _record(tmp_path / "d.jpg", (0, 128, 128))
        with DeciderJudge(url=url, use_cache=False) as judge:
            assert judge(a, b) is None
            assert judge.failure is None

            post_statuses[0] = 200
            assert judge(c, d) == pytest.approx(0.92)
            assert judge.failure is None
            assert judge.judged == 1

            post_statuses[0] = 500
            for i in range(judge.MAX_CONSECUTIVE_ERRORS):
                x = _record(tmp_path / f"x{i}.jpg", (128, 128, 128))
                y = _record(tmp_path / f"y{i}.jpg", (128, 128, 128))
                assert judge(x, y) is None
            assert judge.failure is not None
            assert "stopped" in judge.failure
    finally:
        server.shutdown()
        server.server_close()


def test_image_part_lru_caches_repeated_reads_until_file_changes(tmp_path: Path) -> None:
    import os

    from dedupe import decider

    decider._image_part_data_url_cached.cache_clear()
    img = tmp_path / "photo.jpg"
    Image.new("RGB", (64, 64), (10, 20, 30)).save(img, "JPEG")

    first = decider.image_part(str(img))
    second = decider.image_part(str(img))
    assert first == second
    assert decider._image_part_data_url_cached.cache_info().hits == 1

    # Same-size, same-mtime in-place overwrite updates ctime_ns and must invalidate LRU.
    raw = img.read_bytes()
    st_before = img.stat()
    img2 = tmp_path / "photo2.jpg"
    Image.new("RGB", (64, 64), (200, 10, 10)).save(img2, "JPEG")
    alt = img2.read_bytes()
    if len(alt) < len(raw):
        alt = alt + b"\x00" * (len(raw) - len(alt))
    elif len(alt) > len(raw):
        raw = raw + b"\x00" * (len(alt) - len(raw))
        img.write_bytes(raw)
        first = decider.image_part(str(img))
        st_before = img.stat()
    img.write_bytes(alt)
    os.utime(img, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
    third = decider.image_part(str(img))
    assert third != first


def test_decider_judge_reuses_http11_keep_alive_connection(tmp_path: Path) -> None:
    """Happy-path requests keep the HTTP/1.1 connection open and reuse it without racing."""

    class KeepAliveHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args) -> None:
            pass

        def _reply(self, payload: dict, status: int = 200) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == "/health":
                self._reply({"status": "ready", "images": True})
            elif self.path == "/v1/models":
                self._reply({"data": [{"id": "pplx-decider-flash-v1.2"}]})

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            self._reply({"answers": {"copy": {"type": "choice", "probabilities": {"same": 0.91}}}})

    server = ThreadingHTTPServer(("127.0.0.1", 0), KeepAliveHandler)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        a = _record(tmp_path / "a.jpg", (10, 20, 30))
        b = _record(tmp_path / "b.jpg", (40, 50, 60))
        c = _record(tmp_path / "c.jpg", (70, 80, 90))
        with DeciderJudge(url=url, use_cache=False) as judge:
            assert judge(a, b) == pytest.approx(0.91)
            conn_after_first = judge._conn
            assert conn_after_first is not None and conn_after_first.sock is not None
            assert judge(a, c) == pytest.approx(0.91)
            assert judge._conn is conn_after_first
    finally:
        server.shutdown()
        server.server_close()
