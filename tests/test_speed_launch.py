"""Launch/scan speed behavior: deferred capability and recovery probes,
gzip + versioned static assets, CLI import-light help path, gradient
screening in video frames, and thumbnail derivation from cached variants."""

from __future__ import annotations

import gzip
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np
from PIL import Image

from dedupe import borders
from dedupe.web import app as web_app
from dedupe.web import media as web_media
from dedupe.web.app import WEB_API_VERSION, create_app, detect_capabilities

REPO_ROOT = Path(__file__).resolve().parent.parent


# --- capabilities: provisional answer now, import confirmation later ---------


def test_capabilities_provisional_skips_cv2_import(monkeypatch) -> None:
    monkeypatch.setattr(web_app, "_CAPABILITIES_CACHE", None)
    monkeypatch.setattr(web_app, "_CAPABILITIES_THREAD", None)
    monkeypatch.delitem(sys.modules, "cv2", raising=False)
    caps = detect_capabilities()
    assert set(caps) == {
        "opencv", "yunet_model", "photon", "ffmpeg", "ffprobe",
        "semantic", "decider", "people_score",
    }
    assert all(isinstance(value, bool) for value in caps.values())
    assert "cv2" not in sys.modules
    thread = web_app._CAPABILITIES_THREAD
    assert thread is not None
    thread.join(timeout=10)
    assert web_app._CAPABILITIES_CACHE is not None
    assert all(isinstance(v, bool) for v in web_app._CAPABILITIES_CACHE.values())


# --- recovery runs in background; undo waits for it ---------------------------


def test_recovery_deferred_off_launch_path(monkeypatch) -> None:
    release = threading.Event()

    def blocked_recover():
        assert release.wait(timeout=10)
        return [object()]

    import dedupe.action_journal as journal_module

    monkeypatch.setattr(journal_module, "recover_interrupted_actions", blocked_recover)
    monkeypatch.setattr(web_app, "auto_prune_old_previews", lambda: None)
    client = create_app().test_client()
    status = client.get("/api/status").get_json()
    assert status["recovered_actions"] == 0
    release.set()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if client.get("/api/status").get_json()["recovered_actions"] == 1:
            break
        time.sleep(0.05)
    else:
        raise AssertionError("recovery count never published")


# --- gzip + versioned static assets ------------------------------------------


def test_index_versions_static_assets() -> None:
    client = create_app().test_client()
    html = client.get("/").get_data(as_text=True)
    assert f"/static/app.css?v={WEB_API_VERSION}" in html
    assert f"/static/main.js?v={WEB_API_VERSION}" in html


def test_static_versioned_is_immutable_and_gzips() -> None:
    client = create_app().test_client()
    plain = client.get("/static/app.css")
    assert "immutable" not in (plain.headers.get("Cache-Control") or "")
    versioned = client.get(
        f"/static/app.css?v={WEB_API_VERSION}", headers={"Accept-Encoding": "gzip"}
    )
    assert "immutable" in versioned.headers["Cache-Control"]
    assert versioned.headers.get("Content-Encoding") == "gzip"
    wired = versioned.get_data()
    assert len(wired) < len(plain.get_data())
    assert gzip.decompress(wired) == plain.get_data()


def test_gzip_skipped_without_accept_encoding() -> None:
    client = create_app().test_client()
    response = client.get("/api/status")
    assert response.status_code == 200
    assert response.headers.get("Content-Encoding") is None
    assert response.get_json()["web_api_version"] == WEB_API_VERSION


# --- CLI: help path imports no scan machinery ---------------------------------


def _run_python(args: list[str]) -> subprocess.CompletedProcess:
    import os

    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    return subprocess.run(
        [sys.executable, *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_cli_help_imports_no_engine() -> None:
    result = _run_python(
        [
            "-c",
            (
                "import dedupe.cli as cli; cli.build_parser(); "
                "import sys; "
                "print('engine', 'dedupe.engine' in sys.modules); "
                "print('decider', 'dedupe.decider' in sys.modules); "
                "print('metadata', 'importlib.metadata' in sys.modules)"
            ),
        ]
    )
    assert result.returncode == 0, result.stderr
    assert "engine False" in result.stdout
    assert "decider False" in result.stdout
    assert "metadata False" in result.stdout


def test_cli_help_and_version_run() -> None:
    help_run = _run_python(["-m", "dedupe.cli", "--help"])
    assert help_run.returncode == 0, help_run.stderr
    assert "usage" in help_run.stdout.lower()
    version_run = _run_python(["-m", "dedupe.cli", "--version"])
    assert version_run.returncode == 0, version_run.stderr
    assert version_run.stdout.startswith("dedupe ")


def test_cli_parser_constants_match_sources() -> None:
    from dedupe import cli
    from dedupe.human_detection import DEFAULT_PHOTON_MODEL, HUMAN_BACKENDS
    from dedupe.semantic import DEFAULT_DUPLICATE_THRESHOLD

    assert cli.HUMAN_BACKENDS == HUMAN_BACKENDS
    assert cli.DEFAULT_PHOTON_MODEL == DEFAULT_PHOTON_MODEL
    assert cli.SEMANTIC_DUPLICATE_THRESHOLD == DEFAULT_DUPLICATE_THRESHOLD


# --- gradient screening in _frame_level_bars ----------------------------------


def _gradient_frame(height=480, width=640, *, gradient=True, seed=0):
    rng = np.random.default_rng(seed)
    frame = np.zeros((height, width, 3), dtype=np.uint8)
    if gradient:
        rows = 60
        for y in range(rows):
            t = y / rows
            frame[y] = (int(40 + 100 * t), int(60 + 70 * t), int(120 + 60 * t))
            frame[height - 1 - y] = frame[y]
    frame[80:-80] = rng.integers(35, 225, (height - 160, width, 3), dtype=np.uint8)
    return frame


def _frame_bars(frames, monkeypatch):
    calls = {"count": 0}
    original = borders._detect_gradient_bars

    def spy(rgb, **kwargs):
        calls["count"] += 1
        return original(rgb, **kwargs)

    monkeypatch.setattr(borders, "_detect_gradient_bars", spy)
    lumas = [borders._rgb_to_luma(frame) for frame in frames]
    bars, details = borders._frame_level_bars(
        lumas, loose_allowed=True, rgbs=frames, return_details=True
    )
    return bars, details, calls["count"]


def test_gradient_screen_skips_scan_on_clean_video(monkeypatch) -> None:
    frames = [_gradient_frame(gradient=False, seed=i) for i in range(5)]
    _bars, details, calls = _frame_bars(frames, monkeypatch)
    assert details["gradient"] is None
    # Screened 2 pictured frames, then proved no majority was reachable.
    assert calls == 2


def test_gradient_screen_keeps_full_scan_on_gradient_video(monkeypatch) -> None:
    frames = [_gradient_frame(gradient=True, seed=i) for i in range(5)]
    bars, details, calls = _frame_bars(frames, monkeypatch)
    assert calls == 5
    assert details["gradient"] is not None
    assert bars["balanced"] is not None
    assert abs(bars["balanced"][0] - 60) <= 4


# --- thumbnail derivation ------------------------------------------------------


def test_smaller_variant_derives_from_cached_larger(tmp_path, monkeypatch) -> None:
    rng = np.random.default_rng(3)
    source = tmp_path / "photo.png"
    Image.fromarray(rng.integers(0, 255, (700, 900, 3), dtype=np.uint8)).save(source)
    cache_dir = tmp_path / "thumbs"
    preview = web_media.cached_thumbnail(source, variant="preview", cache_dir=cache_dir)
    assert preview is not None

    def forbidden_generate(*_args, **_kwargs):
        raise AssertionError("source decode must not run when derivation is possible")

    monkeypatch.setattr(web_media, "generate_thumbnail_bytes", forbidden_generate)
    grid = web_media.cached_thumbnail(source, variant="grid", cache_dir=cache_dir)
    assert grid is not None
    with Image.open(grid[0]) as derived:
        assert max(derived.size) <= 512


def test_full_variant_never_derives(tmp_path, monkeypatch) -> None:
    calls = {"count": 0}
    original = web_media.generate_thumbnail_bytes

    def counting_generate(path, *, variant):
        calls["count"] += 1
        return original(path, variant=variant)

    rng = np.random.default_rng(4)
    source = tmp_path / "photo.png"
    Image.fromarray(rng.integers(0, 255, (300, 400, 3), dtype=np.uint8)).save(source)
    cache_dir = tmp_path / "thumbs"
    assert web_media.cached_thumbnail(source, variant="preview", cache_dir=cache_dir) is not None
    monkeypatch.setattr(web_media, "generate_thumbnail_bytes", counting_generate)
    assert web_media.cached_thumbnail(source, variant="full", cache_dir=cache_dir) is not None
    assert calls["count"] == 1
