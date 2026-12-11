"""Short scan paths and monitoring from the shared setup form."""

from __future__ import annotations

import shutil
import time

import pytest
from PIL import Image
from playwright.sync_api import expect
from test_browser_workflow import _serve_app

from dedupe.web.app import create_app


def _app(tmp_path):
    return create_app(
        review_session_path=tmp_path / "review.json", cache_path=tmp_path / "cache.sqlite3"
    )


def _start(client, app, folder, **options):
    response = client.post(
        "/api/scan",
        json={"paths": [str(folder)], "similar": False, **options},
        headers={"X-Dedupe-Token": app.config["DEDUPE_CSRF_TOKEN"]},
    )
    assert response.status_code == 200, response.get_json()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        status = client.get("/api/status").get_json()
        if not status["scanning"]:
            return status
        time.sleep(0.02)
    pytest.fail("Scan did not finish")


def test_failed_scan_does_not_enable_monitoring(tmp_path):
    app = _app(tmp_path)
    client = app.test_client()
    status = _start(client, app, tmp_path / "missing", monitor_as="Bad path")
    assert status["error"]
    assert not status["monitors"]
    assert not client.get("/api/jobs").get_json()["jobs"]


def test_monitor_failure_keeps_review_and_reports_error(tmp_path, monkeypatch):
    media = tmp_path / "media"
    media.mkdir()
    Image.new("RGB", (40, 30), "teal").save(media / "original.png")
    shutil.copyfile(media / "original.png", media / "copy.png")
    app = _app(tmp_path)

    def unavailable(*args):
        raise OSError("watch unavailable")

    monkeypatch.setattr(app.extensions["dedupe_monitor"], "start", unavailable)
    client = app.test_client()
    status = _start(client, app, media, paths=str(media), monitor_as="Camera roll")
    assert "watch unavailable" in status["error"]
    assert status["summary"]["exact_groups"] == 1
    assert not status["monitors"]
    job, = client.get("/api/jobs").get_json()["jobs"]
    assert job["settings"]["paths"] == [str(media)]
    assert not job["monitor"]
    assert "monitor_as" not in job["settings"]


@pytest.mark.e2e
@pytest.mark.parametrize("native", [True, False])
def test_quick_scan_and_monitor(page, tmp_path, monkeypatch, native):
    if native:
        monkeypatch.setenv("DEDUPE_NATIVE_SHELL", "1")
    folder = tmp_path / "Camera roll"
    folder.mkdir()
    for i, color in enumerate(("coral", "blue")):
        file = folder / f"{i}.png"
        Image.new("RGB", (90, 60), color).save(file)
        shutil.copyfile(file, folder / f"copy{i}.png")
    app = _app(tmp_path)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    with _serve_app(app) as url:
        try:
            page.goto(url, wait_until="domcontentloaded")
            if native:
                page.locator("#editPaths").click()
            page.fill("#paths", str(folder))
            if native:
                page.locator("#btnMacScanOptions").click()
            page.locator('[data-check="optBlackBorders"]').click()
            expect(page.locator("#scanPreset")).to_have_value("essentials")
            expect(page.locator("#optBlackBorders")).to_be_checked()
            page.locator("#watchAfterScan").check()
            with page.expect_request("**/api/scan") as request:
                page.click("#btnScan")
            body = request.value.post_data_json
            assert body["monitor_as"] == folder.name
            assert body["exact"] and body["similar"] and body["find_black_borders"]
            shortcut = page.locator("#macMonitoring" if native else "#btnMonitorStatus")
            expect(shortcut).to_be_visible(timeout=20_000)
            expect(page.locator("#countExact")).to_have_text("2")
            if native:
                expect(page.locator("#macGroupPosition")).to_have_text("1 of 2")
                page.locator("#macNextGroup").click()
                expect(page.locator("#macGroupPosition")).to_have_text("2 of 2")
            page.locator('.tab[data-kind="all_files"]').click()
            expect(page.locator("#members .card")).to_have_count(4)
            scan_id = page.request.get(f"{url}/api/status").json()["scan_id"]
            shortcut.click()
            expect(page.locator("#monitorHeading")).to_be_focused()
            if native:
                picker = page.locator("#macPathPicker").bounding_box()
                button = page.locator("#btnPickFolder").bounding_box()
                assert button["y"] + button["height"] <= picker["y"] + picker["height"]
            review = page.locator('[data-action="review-duplicates"]')
            expect(review).to_contain_text("duplicate groups")
            review.click()
            expect(page.locator('.tab[data-kind="exact"]')).to_have_attribute(
                "aria-selected", "true"
            )
            if native:
                expect(page.locator("#macGroupPosition")).to_have_text("2 of 2")
            status = page.request.get(f"{url}/api/status").json()
            assert status["scan_id"] == scan_id
            assert len(status["monitors"]) == 1
            assert "monitor_as" not in status["scan_settings"]
            shortcut.click()
            page.locator('#monitorJobsList [data-action="stop"]').click()
            expect(shortcut).to_be_hidden()
            assert not errors
        finally:
            app.extensions["dedupe_monitor"].stop_all()


@pytest.mark.e2e
def test_browse_skips_detectors_and_redundant_detail_load(page, tmp_path, monkeypatch):
    monkeypatch.setenv("DEDUPE_NATIVE_SHELL", "1")
    folder = tmp_path / "photos"
    folder.mkdir()
    Image.new("RGB", (50, 50), "teal").save(folder / "photo.png")
    app = _app(tmp_path)
    requests = []
    page.on("request", lambda request: requests.append(request.url))
    with _serve_app(app) as url:
        page.goto(url)
        page.click("#editPaths")
        page.fill("#paths", str(folder))
        page.click('[data-preset="browse"]')
        with page.expect_request("**/api/scan") as request:
            page.click("#btnScan")
        body = request.value.post_data_json
        assert not any(body[k] for k in (
            "exact", "similar", "find_black_borders", "find_no_humans", "semantic",
            "count_faces", "video_versions", "find_low_resolution", "random_review_count"
        ))
        expect(page.locator('#members .card')).to_have_count(1)
        expect(page.locator('.tab[data-kind="all_files"]')).to_have_attribute(
            "aria-selected", "true"
        )
        assert not any("/api/groups/" in path for path in requests)
        assert any("/api/events?groups=0" in path for path in requests)
        page.locator('.tab[data-kind="crop"]').click()
        expect(page.locator("#macEmptyTitle")).to_have_text("Check disabled")
        page.click("#macEmptyNext")
        expect(page.locator("#detailBody")).to_be_visible()
