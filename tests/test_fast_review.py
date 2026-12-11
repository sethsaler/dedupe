"""Rapid single-file review, with only scratch files and a private Trash."""

from hashlib import sha256
from pathlib import Path

import pytest
from PIL import Image
from playwright.sync_api import expect
from test_browser_workflow import _serve_app

from dedupe.models import FileRecord, GroupKind, MediaType, ReviewGroup, ScanResult
from dedupe.web.app import create_app


def _review(tmp_path, monkeypatch, count, *, kind=None, protected=None):
    root = tmp_path / "media"
    root.mkdir()
    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(
        "dedupe.actions._send_to_trash", lambda source, batch=None: source.rename(trash / source.name)
    )
    records = []
    for index in range(count):
        path = root / f"{index:04}.png"
        Image.new("RGB", (60, 48), "teal").save(path)
        stat = path.stat()
        records.append(FileRecord(
            str(path), stat.st_size, stat.st_mtime, MediaType.IMAGE, ".png",
            device=stat.st_dev, inode=stat.st_ino, mtime_ns=stat.st_mtime_ns, width=60, height=48,
            sha256=sha256(path.read_bytes()).hexdigest(), protected=index == protected,
        ))
    paths = [record.path for record in records]
    groups = []
    if kind:
        groups.append(ReviewGroup(
            "dupes", kind, MediaType.IMAGE, records,
            suggested_keep=paths[0], selected_for_removal=paths[1:],
        ))
    app = create_app(
        ScanResult(roots=[str(root)], files=records, groups=groups),
        review_session_path=tmp_path / "session.json",
    )
    app.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hashes.sqlite3")
    return app, paths


@pytest.mark.parametrize("kind", [GroupKind.EXACT, GroupKind.SIMILAR])
def test_files_trash_updates_duplicate_keeper_marks_and_preflight(tmp_path, monkeypatch, kind):
    app, paths = _review(tmp_path, monkeypatch, 3, kind=kind)
    client = app.test_client()
    headers = {"X-Dedupe-Token": app.config["DEDUPE_CSRF_TOKEN"]}
    snapshot = client.get("/api/groups?kind=all_files").get_json()
    scan_id = client.get("/api/status").get_json()["scan_id"]
    args = {"group_id": snapshot["groups"][0]["id"], "scan_id": scan_id, "dry_run": False}

    def trash(path, version):
        return client.post("/api/review-candidate/delete", headers=headers, json={
            **args, "path": path, "candidate_groups_version": version,
        })

    first = trash(paths[0], snapshot["groups_version"]).get_json()
    assert first["candidate_update"]["deleted_paths"] == [paths[0]]
    assert "members" not in first["candidate_update"]
    live = client.get("/api/groups/dupes").get_json()
    assert first["duplicate_updates"] == [live]
    assert live["suggested_keep"] in paths[1:]
    if kind == GroupKind.SIMILAR:
        # Both survivors matched the missing reference, not necessarily each other.
        assert live["match_basis"] == "reference_removed"
        assert not live["selected_for_removal"]
        for api, options in (
            ("smart-select", {}), ("smart-select", {"group_id": "dupes"}),
            ("selection/bulk", {"operation": "select_all"}),
        ):
            response = client.post(f"/api/{api}", headers=headers, json={
                "scan_id": scan_id, **options,
            })
            assert response.status_code == 200
            assert not client.get("/api/groups/dupes").get_json()["selected_for_removal"]
        live = client.post("/api/selection", headers=headers, json={
            "scan_id": scan_id, "group_id": "dupes",
            "selected": [p for p in paths[1:] if p != live["suggested_keep"]],
        }).get_json()
    assert set(live["selected_for_removal"]) == set(paths[1:]) - {live["suggested_keep"]}
    preview = client.post("/api/action", headers=headers, json={
        "scan_id": scan_id, "action": "trash", "kinds": kind.value, "dry_run": True,
    }).get_json()
    assert preview["fail_count"] == 0
    assert [item["path"] for item in preview["items"]] == live["selected_for_removal"]

    # A client with a stale inventory receives the complete group.
    second_path = live["selected_for_removal"][0]
    assert len(trash(second_path, -1).get_json()["members"]) == 3
    assert not client.get("/api/groups/dupes").get_json()["selected_for_removal"]
    assert trash(live["suggested_keep"], snapshot["groups_version"]).status_code == 400
    assert Path(live["suggested_keep"]).exists()
    for path in (second_path, paths[0]):
        response = client.post("/api/review-candidate/undo", headers=headers, json={
            **args, "path": path,
        })
        assert response.status_code == 200 and Path(path).exists()
    restored = client.get("/api/groups/dupes").get_json()
    assert restored["suggested_keep"] == paths[0]
    assert restored["match_basis"] is None
    expected = paths[1:] if kind == GroupKind.EXACT else [second_path]
    assert restored["selected_for_removal"] == expected


@pytest.mark.e2e
@pytest.mark.parametrize("native", [False, True])
def test_keyboard_trash_advances_once_and_honors_protection(page, tmp_path, monkeypatch, native):
    if native:
        monkeypatch.setenv("DEDUPE_NATIVE_SHELL", "1")
    app, paths = _review(tmp_path, monkeypatch, 5, protected=3)
    with _serve_app(app) as url:
        page.goto(url)
        page.locator('.tab[data-kind="all_files"]').click()
        cards = page.locator("#members .triage-card")
        focus = page.locator("#members .triage-card.focused")
        cards.nth(1).locator(".thumb-wrap").focus()
        expect(focus).to_have_attribute("data-path", paths[1])
        with page.expect_response("**/api/review-candidate/delete") as response:
            page.keyboard.down("d")
            page.keyboard.down("d")  # OS repeat
            page.keyboard.up("d")
        assert response.value.json()["candidate_update"]["deleted_paths"] == [paths[1]]
        expect(focus).to_have_attribute("data-path", paths[2])
        expect(focus.locator(".thumb-wrap")).to_be_focused()
        page.keyboard.press("Space")
        expect(page.locator("#toast")).to_contain_text("Moved 0002.png")
        expect(focus).to_have_attribute("data-path", paths[3])
        page.keyboard.press("Delete")  # protected
        page.keyboard.press("ArrowLeft")
        expect(focus).to_have_attribute("data-path", paths[2])
        page.keyboard.press("Delete")  # already deleted, no fallback to another file
        page.keyboard.press("Control+z")
        expect(page.locator("#toast")).to_contain_text("restored")
        expect(cards.locator(".undo-delete")).to_have_count(1)
        assert [Path(path).exists() for path in paths] == [True, False, True, True, True]


@pytest.mark.e2e
def test_focus_browsing_preserves_the_live_path_and_view_order(page, tmp_path, monkeypatch):
    app, paths = _review(tmp_path, monkeypatch, 7)
    with _serve_app(app) as url:
        page.goto(url)
        page.locator('.tab[data-kind="all_files"]').click()
        page.locator("#memberSort").select_option("largest")
        page.locator("#members .card").first.locator(".thumb-wrap").click()
        expect(page.locator("#toast")).to_contain_text("Moved 0000.png")
        page.locator("#members .card").nth(3).locator(".name").click()
        page.locator("#btnFocusView").click()
        focus = page.locator("#members .card.focused")
        expect(focus).to_have_attribute("data-path", paths[3])
        page.keyboard.press("ArrowRight")
        expect(focus).to_have_attribute("data-path", paths[4])
        expect(page.locator("#memberPagination .member-page-summary")).to_have_text("4 of 6")
        focus.locator(".inspect-media").click()
        expect(page.locator("#lbCounter")).to_have_text("4 / 6")
        expect(page.locator("#lbMeta")).to_have_text(paths[4])
        page.keyboard.press("Escape")
        page.locator("#btnGalleryView").click()
        expect(focus).to_have_attribute("data-path", paths[4])
        page.keyboard.press("ArrowLeft")
        expect(focus).to_have_attribute("data-path", paths[3])


@pytest.mark.e2e
def test_trash_advances_across_windowed_batches(page, tmp_path, monkeypatch):
    app, paths = _review(tmp_path, monkeypatch, 240)
    with _serve_app(app) as url:
        page.goto(url)
        page.locator('.tab[data-kind="all_files"]').click()
        last = page.locator("#members .member-batch").first.locator(".card").last
        last.scroll_into_view_if_needed()
        index = int(last.get_attribute("data-index"))
        last.locator(".thumb-wrap").focus()
        page.keyboard.press("Delete")
        expect(page.locator("#members .focused")).to_have_attribute("data-path", paths[index + 1])
        expect(page.locator("#toast")).to_contain_text("Moved")
        assert not Path(paths[index]).exists()
        assert page.locator("#members .card").count() < 120


@pytest.mark.e2e
def test_files_trash_and_undo_update_affected_exact_cards(page, tmp_path, monkeypatch):
    monkeypatch.setenv("DEDUPE_NATIVE_SHELL", "1")
    app, paths = _review(tmp_path, monkeypatch, 2, kind=GroupKind.EXACT)
    with _serve_app(app) as url:
        page.goto(url)
        page.locator('.tab[data-kind="all_files"]').click()
        page.locator("#members .triage-card").first.locator(".thumb-wrap").click()
        expect(page.locator("#toast")).to_contain_text("Moved 0000.png")
        page.locator('.tab[data-kind="exact"]').click()
        expect(page.locator("#members .copy-row.deleted")).to_have_attribute("data-path", paths[0])
        expect(page.locator("#members .copy-row.deleted img")).to_have_count(0)
        expect(page.locator("#members .sel-cb:checked")).to_have_count(0)
        expect(page.locator("#members .copy-row:not(.deleted)")).to_contain_text("Suggested keeper")
        page.locator("#toastAction").click()
        expect(page.locator("#toast")).to_contain_text("restored")
        expect(page.locator("#members .copy-row.deleted")).to_have_count(0)
        expect(page.locator("#members .sel-cb:checked")).to_have_attribute("data-path", paths[1])


@pytest.mark.e2e
def test_lightbox_rejected_trash_restores_one_entry_in_sort_order(page, tmp_path, monkeypatch):
    app, paths = _review(tmp_path, monkeypatch, 4)
    with _serve_app(app) as url:
        page.goto(url)
        page.locator('.tab[data-kind="all_files"]').click()
        page.locator("#members .triage-card .thumb-wrap").nth(1).focus()
        page.keyboard.press("Enter")
        expect(page.locator("#lbMeta")).to_have_text(paths[1])
        # Invalidate the scanned record after previewing it.
        Path(paths[1]).write_bytes(b"changed after scan")
        page.keyboard.press("d")
        expect(page.locator("#toast.error")).to_contain_text("changed since scan")
        expect(page.locator("#lbCounter")).to_have_text("2 / 4")
        expect(page.locator("#lbMeta")).to_have_text(paths[1])
        page.keyboard.press("ArrowRight")
        expect(page.locator("#lbMeta")).to_have_text(paths[2])
        assert all(Path(path).exists() for path in paths)


@pytest.mark.e2e
def test_trash_during_paged_refresh_survives_late_duplicate_page(page, tmp_path, monkeypatch):
    app, paths = _review(tmp_path, monkeypatch, 4, kind=GroupKind.EXACT)
    result = app.extensions["dedupe_state"]["result"]
    files = next(g for g in result.groups if g.kind == GroupKind.ALL_FILES)
    exact = next(g for g in result.groups if g.kind == GroupKind.EXACT)
    # Files is interactive on page one. Its overlapping Exact group arrives last.
    fillers = [
        ReviewGroup(f"set-{i}", GroupKind.SETS, MediaType.IMAGE, result.files[2:])
        for i in range(249)
    ]
    result.groups = [files, *fillers, exact]
    result.recompute_stats()
    last_page = "/api/groups?kind=all&offset=250&limit=250"
    stale = app.test_client().get(last_page).get_json()
    with _serve_app(app) as url:
        page.goto(url)
        page.locator('.tab[data-kind="all_files"]').click()
        expect(page.locator("#members .triage-card")).to_have_count(4)
        pending = []
        page.route("**" + last_page, lambda route: pending.append(route), times=1)
        with page.expect_request(url + last_page):
            page.evaluate("""async () => {
              const {loadGroups} = await import('/static/groups.js');
              window.pagedRefresh = loadGroups();
            }""")
        page.locator("#members .triage-card .thumb-wrap").first.click()
        expect(page.locator("#toast")).to_contain_text("Moved 0000.png")
        assert not Path(paths[0]).exists()
        pending[0].fulfill(json=stale)
        page.evaluate("window.pagedRefresh")
        expect(page.locator("#members .triage-card.deleted")).to_have_attribute(
            "data-path", paths[0],
        )
        duplicate = page.evaluate("""async () => {
          const {state} = await import('/static/state.js');
          return state.allGroups.find(group => group.kind === 'exact');
        }""")
        assert duplicate["deleted_paths"] == [paths[0]]
        assert duplicate["suggested_keep"] != paths[0]
        page.locator("#toastAction").click()
        expect(page.locator("#toast")).to_contain_text("restored")
        expect(page.locator("#members .triage-card.deleted")).to_have_count(0)
        assert Path(paths[0]).exists()
