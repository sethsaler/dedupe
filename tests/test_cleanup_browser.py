"""User-facing protected-library, saved-job, and durable-history workflow."""

import shutil
import threading

import pytest
from PIL import Image
from playwright.sync_api import expect
from test_borders import _framed
from test_browser_workflow import _serve_app
from werkzeug.serving import make_server

from dedupe.web.app import create_app


@pytest.mark.e2e
def test_protected_job_and_history_survive_reload(page, tmp_path):
    archive = tmp_path / "archive"
    inbox = tmp_path / "inbox"
    archive.mkdir()
    inbox.mkdir()
    original = archive / "original.png"
    duplicate = inbox / "copy.png"
    Image.new("RGB", (80, 60), "coral").save(original)
    shutil.copyfile(original, duplicate)
    app = create_app(review_session_path=tmp_path / "review.json",
                     cache_path=tmp_path / "cache.sqlite3")
    server = make_server("127.0.0.1", 0, app, threaded=True)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: errors.append(message.text)
            if message.type == "error" else None)
    try:
        page.goto(f"http://127.0.0.1:{server.server_port}")
        page.locator("#paths").fill(str(inbox))
        page.locator("#protectedFolders").fill(str(archive))
        page.locator("#cleanupJobName").fill("Inbox against archive")
        page.locator("#btnSaveJob").click()
        expect(page.locator("#cleanupJob option")).to_have_count(2)
        page.locator("#btnScan").click()
        expect(page.locator("#countExact")).to_have_text("1", timeout=20_000)
        expect(page.locator("#btnScan")).to_be_enabled()
        page.locator('.tab[data-kind="exact"]').click()
        page.locator(".group-item").first.click()
        expect(page.locator("#members .protected-label")).to_have_text("Protected library")
        expect(page.locator("#members .sel-cb:checked")).to_have_count(1)

        # Only the inbox copy can be trashed, and history can restore it after reload.
        page.locator("#btnTrashExact").click()
        expect(page.locator("#modalBackdrop")).to_be_visible()
        with page.expect_response(lambda response: response.url.endswith("/api/action")
                                  and not response.request.post_data_json.get("dry_run", True)) as executed:
            page.locator("#modalConfirm").click()
        assert executed.value.json()["success_count"] == 1
        expect(page.locator("#modalBackdrop")).to_be_hidden()
        expect(page.locator("#toast")).to_contain_text("Done", timeout=15_000)
        assert original.exists() and not duplicate.exists()
        page.reload()
        page.locator("#btnHistory").click()
        restore = page.locator("[data-history-restore]").first
        expect(restore).to_be_visible()
        restore.click()
        expect(page.locator("#modalBackdrop")).to_be_visible()
        page.locator("#modalConfirm").click()
        expect(page.locator("#toast")).to_contain_text("Restored", timeout=15_000)
        assert original.read_bytes() == duplicate.read_bytes()

        page.locator("#btnCloseHistory").click()
        if "collapsed" in page.locator("#scanPanel").get_attribute("class"):
            page.locator("#scanCollapse").click()
        page.locator("#cleanupJob").select_option(label="Inbox against archive")
        expect(page.locator("#protectedFolders")).to_have_value(str(archive))
        expect(page.locator("#btnResumeJob")).to_be_enabled()
        page.locator("#btnResumeJob").click()
        expect(page.locator("#progressMsg")).to_contain_text("Resumed")
        assert not errors
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


@pytest.mark.e2e
def test_monitor_surfaces_crop_from_a_new_arrival(page, tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    Image.new("RGB", (80, 60), "coral").save(inbox / "original.png")
    other = tmp_path / "other"
    other.mkdir()
    Image.new("RGB", (80, 60), "blue").save(other / "other.png")
    framed = tmp_path / "letterboxed.png"
    Image.fromarray(_framed(640, 480, top=60, bottom=60)).save(framed)
    original_bytes = framed.read_bytes()

    app = create_app(review_session_path=tmp_path / "review.json",
                     cache_path=tmp_path / "cache.sqlite3")
    with _serve_app(app) as url:
        try:
            page.goto(url, wait_until="domcontentloaded")
            expect(page.locator("#optBlackBorders")).not_to_be_checked()
            page.locator("#paths").fill(str(inbox))
            page.locator("#cleanupJobName").fill("Inbox watch")
            page.locator("#btnSaveJob").click()
            expect(page.locator("#cleanupJob option")).to_have_count(2)
            page.locator("#btnScan").click()
            expect(page.locator("#progressMsg")).to_contain_text("Done", timeout=20_000)
            page.locator("#scanCollapse").click()
            page.locator("#btnMonitorJob").click()
            expect(page.locator("#monitorJobsList")).to_contain_text("Last checked", timeout=15_000)
            page.locator("#scanCollapse").click()

            arrival = framed.rename(inbox / framed.name)
            shortcut = page.locator("#btnMonitorStatus")
            expect(shortcut).to_contain_text("1 crop to review", timeout=30_000)
            scan_id = page.request.get(f"{url}/api/status").json()["scan_id"]
            search = page.locator("#resultSearch")
            search.fill("no matching filename")
            shortcut.click()
            review = page.locator('#monitorJobsList [data-action="review-crops"]')
            expect(review).to_have_accessible_name("Review 1 crop for Inbox watch")
            review.click()
            card = page.locator("#members .crop-card")
            expect(card).to_have_attribute("data-path", str(arrival))
            expect(search).to_have_value("")
            expect(page.locator('[data-crop-filter="pending"]')).to_have_attribute("aria-pressed", "true")
            assert page.request.get(f"{url}/api/status").json()["scan_id"] == scan_id

            # Open another scan to exercise the shortcut's saved-job resume path.
            shortcut.click()
            page.locator("#cleanupJob").select_option("")
            page.locator("#paths").fill(str(other))
            page.locator("#btnScan").click()
            expect(page.locator("#progressMsg")).to_contain_text("Done", timeout=20_000)
            expect(shortcut).to_contain_text("1 crop to review")
            shortcut.click()
            review.click()
            expect(card).to_have_count(1)
            expect(card).to_have_attribute("data-path", str(arrival))
            card.locator(".crop-skip").click()
            expect(shortcut).to_have_text("Monitoring 1 job", timeout=15_000)
            shortcut.click()
            expect(review).to_be_hidden()
            assert arrival.read_bytes() == original_bytes
        finally:
            app.extensions["dedupe_monitor"].stop_all()
