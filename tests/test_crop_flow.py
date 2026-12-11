"""Crop queue scope, batch safety and keyboard continuity."""

from pathlib import Path

import pytest
from PIL import Image
from test_borders import _crop_app, _record

from dedupe.borders import BORDER_LEVELS_SIGNATURE, BORDER_SIGNATURE
from dedupe.decision_log import read_decisions
from dedupe.engine import run_scan
from dedupe.grouping import build_crop_groups
from dedupe.models import GroupKind, MediaType, ScanResult
from dedupe.web.app import create_app


@pytest.mark.parametrize("endpoint", ["apply-filtered", "skip-all"])
def test_crop_batch_refuses_invalid_or_changed_subset(tmp_path, monkeypatch, endpoint):
    app, client, headers, scan_id, group, _ = _crop_app(tmp_path, monkeypatch)
    first, second = group.members
    second.protected = True
    before = Path(first.path).read_bytes()
    base = {"group_id": group.id, "scan_id": scan_id}

    def submit(**kwargs):
        return client.post(f"/api/crop/{endpoint}", json={**base, **kwargs}, headers=headers)

    assert submit().status_code == 400
    for paths in ([], None, first.path, [first.path, first.path], [1], [""]):
        assert submit(paths=paths).status_code == 400
    assert submit(paths=[first.path], scan_id="stale").status_code == 409
    assert submit(paths=[first.path, second.path]).status_code == 409
    assert submit(paths=[first.path, "missing.png"]).status_code == 409
    second.protected = False
    app.extensions["dedupe_state"]["deleted_files"][second.path] = "trash"
    assert submit(paths=[first.path, second.path]).status_code == 409
    assert not group.reviewed_paths
    assert Path(first.path).read_bytes() == before


def test_skip_batch_keeps_individual_decisions_and_rescan_cache(tmp_path, monkeypatch):
    app, client, headers, scan_id, group, _ = _crop_app(
        tmp_path, monkeypatch, names=("a.png", "b.png", "c.png")
    )
    paths = [m.path for m in group.members[:2]]
    log = tmp_path / "decisions.jsonl"
    app.config["DEDUPE_DECISION_LOG_PATH"] = log
    response = client.post(
        "/api/crop/skip-all", headers=headers,
        json={"group_id": group.id, "scan_id": scan_id, "paths": paths},
    )
    assert response.status_code == 200
    assert response.get_json()["reviewed_paths"] == paths
    events, errors = read_decisions(log)
    assert not errors
    assert [e["file"]["path"] for e in events] == paths
    assert all(e["decision"] == "skipped" and e["source"] == "bulk" for e in events)
    result = run_scan(
        [tmp_path / "media"], find_black_borders=True, cache_path=app.config["DEDUPE_CACHE_PATH"]
    )
    remaining = [m.path for g in result.groups if g.kind == GroupKind.CROP for m in g.members]
    assert remaining == [group.members[2].path]


@pytest.mark.e2e
def test_filtered_crop_editor_and_batch_never_target_hidden_files(page, tmp_path, monkeypatch):
    from playwright.sync_api import expect
    from test_browser_workflow import _serve_app

    app, _, _, _, group, _ = _crop_app(
        tmp_path, monkeypatch, names=("a.png", "b.png", "c.png")
    )
    hidden = group.members[1]
    hidden.media_type = MediaType.VIDEO
    before = Path(hidden.path).read_bytes()
    with _serve_app(app) as url:
        page.goto(url)
        page.locator('.tab[data-kind="crop"]').click()
        page.locator('[data-crop-filter="images"]').click()
        expect(page.locator("#btnReviewCrops")).to_have_text("Review in editor · 2")
        page.locator("#btnReviewCrops").click()
        expect(page.locator("#ceCount")).to_have_text("1 of 2 to review")
        page.keyboard.press("]")
        expect(page.locator("#ceName")).to_have_text(Path(group.members[2].path).name)
        page.keyboard.press("Escape")
        expect(page.locator("#btnCropAll")).to_have_text("Crop 2 in this view")
        page.locator("#btnCropAll").click()
        expect(page.locator("#modalBody")).to_contain_text("Only matching files")
        with page.expect_response("**/api/crop/apply-filtered") as applied:
            page.locator("#modalConfirm").click()
        assert applied.value.ok
        expect(page.locator("#members .crop-card.cropped")).to_have_count(2)
        assert Path(hidden.path).read_bytes() == before
        assert hidden.path not in group.reviewed_paths


@pytest.mark.e2e
def test_pending_keeps_thumbnails_and_skips_the_rest_in_one_request(page, tmp_path, monkeypatch):
    from playwright.sync_api import expect
    from test_browser_workflow import _serve_app

    app, _, _, _, group, _ = _crop_app(
        tmp_path, monkeypatch, names=("a.png", "b.png", "c.png", "d.png")
    )
    with _serve_app(app) as url:
        page.goto(url)
        page.locator('.tab[data-kind="crop"]').click()
        page.locator('[data-crop-filter="pending"]').click()
        cards = page.locator("#members .crop-card")
        expect(cards).to_have_count(4)
        cards.nth(2).locator(".crop-image").evaluate("img => img.dataset.marker = 'kept'")
        cards.nth(1).locator(".crop-box").focus()
        page.keyboard.press("x")
        expect(cards).to_have_count(3)
        expect(cards.nth(1).locator(".crop-image")).to_have_attribute("data-marker", "kept")
        expect(cards.nth(1).locator(".crop-thumb")).to_be_focused()
        page.keyboard.down("x")
        expect(cards).to_have_count(2)
        page.keyboard.down("x")  # key repeat must not decide another candidate
        page.keyboard.up("x")
        requests = []
        page.on("request", lambda r: requests.append(r.url) if "/api/crop/skip" in r.url else None)
        page.locator("#btnSkipAllCrops").click()
        page.locator("#modalConfirm").click()
        expect(cards).to_have_count(0)
        assert requests == [url + "/api/crop/skip-all"]
        assert len(group.reviewed_paths) == 4


@pytest.mark.e2e
def test_crop_keyboard_and_editor_cross_page_boundary(page, tmp_path, monkeypatch):
    from playwright.sync_api import expect
    from test_browser_workflow import _serve_app

    monkeypatch.setenv("DEDUPE_THUMBNAIL_CACHE_DIR", str(tmp_path / "thumbs"))
    records = []
    for i in range(52):
        path = tmp_path / f"{i:02}.png"
        Image.new("RGB", (320, 240), "blue").save(path)
        rec = _record(path)
        rec.border_crop = "0,30,320,210,320,240"
        rec.border_signature = BORDER_SIGNATURE
        rec.border_levels_signature = BORDER_LEVELS_SIGNATURE
        records.append(rec)
    app = create_app(
        ScanResult(roots=[str(tmp_path)], files=records, groups=build_crop_groups(records)),
        review_session_path=tmp_path / "session.json",
    )
    with _serve_app(app) as url:
        page.goto(url)
        page.locator('.tab[data-kind="crop"]').click()
        cards = page.locator("#members .crop-card")
        expect(cards).to_have_count(50)
        cards.last.locator(".crop-box").focus()
        page.keyboard.press("e")
        page.keyboard.press("]")
        expect(page.locator("#ceName")).to_have_text("50.png")
        page.keyboard.press("Escape")
        expect(cards).to_have_count(2)
        expect(cards.first.locator(".crop-box")).to_be_focused()
        page.keyboard.press("Escape")
        page.keyboard.press("ArrowLeft")
        expect(cards).to_have_count(50)
        expect(cards.last.locator(".crop-thumb")).to_be_focused()
        page.keyboard.press("x")
        expect(cards).to_have_count(2)
        expect(cards.first.locator(".crop-thumb")).to_be_focused()
