"""Protected-library and named cleanup-job regression tests."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
from PIL import Image

from dedupe.engine import run_scan
from dedupe.jobs import JobStore, file_identity, focus_new_arrivals
from dedupe.models import GroupKind, ScanResult, effective_selected_paths
from dedupe.monitor import MonitorChange
from dedupe.review_session import load_review_session, save_review_session
from dedupe.web import app as web


@pytest.fixture
def make_app(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(web, "detect_capabilities", dict)
    applications = []

    def make(result=None):
        app = web.create_app(result, review_session_path=tmp_path / "review.json",
                             cache_path=tmp_path / "cache.sqlite3")
        applications.append(app)
        return app

    yield make
    for app in applications:
        timer = app.extensions["dedupe_state"].get("persist_timer")
        if timer:
            timer.cancel()
        monitor = app.extensions.get("dedupe_monitor")
        if monitor:
            monitor.stop_all()


def _image(path: Path, color=(30, 80, 140)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (32, 32), color).save(path)
    return path


def _scan(root: Path, protected=None) -> ScanResult:
    return run_scan([root], protected_folders=protected, similar=False,
                    find_low_resolution=False, random_review_count=0, use_cache=False)


def _headers(app):
    return {"X-Dedupe-Token": app.config["DEDUPE_CSRF_TOKEN"]}


def _scan_id(client):
    return client.get("/api/status").get_json()["scan_id"]


def _settings(root: Path, protected=None):
    return {"paths": [str(root)], "protected_folders": protected or [],
            "similar": False, "find_low_resolution": False,
            "random_review_count": 0, "use_cache": False}


def _save_job(client, app, name, settings):
    response = client.post("/api/jobs", json={"name": name, "settings": settings},
                           headers=_headers(app))
    assert response.status_code == 200, response.get_json()
    return response.get_json()["id"]


def _run_job(client, app, job_id, **kwargs):
    response = client.post("/api/scan", json={"job_id": job_id, **kwargs},
                           headers=_headers(app))
    assert response.status_code == 200, response.get_json()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status = client.get("/api/status").get_json()
        if not status["scanning"]:
            assert not status.get("last_error"), status
            return status
        time.sleep(0.01)
    pytest.fail("cleanup job did not finish")


def _groups(client, kind="exact"):
    return client.get(f"/api/groups?kind={kind}").get_json()["groups"]


def test_protected_library_is_compared_but_never_selected_or_moved(
    tmp_path: Path, make_app,
) -> None:
    original = _image(tmp_path / "library" / "original.png")
    library_copy = _image(tmp_path / "library" / "second.png")
    incoming = _image(tmp_path / "inbox" / "incoming.png")
    result = _scan(incoming.parent, [str(original.parent)])
    (group,) = result.groups
    assert {m.path for m in group.members} == {str(original), str(library_copy), str(incoming)}
    assert group.suggested_keep in {str(original), str(library_copy)}
    assert effective_selected_paths(result.groups) == [str(incoming)]

    app = make_app(result)
    client = app.test_client()
    response = client.post("/api/selection", headers=_headers(app), json={
        "scan_id": _scan_id(client), "group_id": group.id,
        "selected": [m.path for m in group.members],
    })
    assert response.status_code == 200
    assert response.get_json()["selected_for_removal"] == [str(incoming)]
    destination = tmp_path / "quarantine"
    request = {"action": "quarantine", "kinds": "exact", "quarantine_dir": str(destination),
               "scan_id": _scan_id(client)}
    preview = client.post("/api/action", headers=_headers(app),
                          json={**request, "dry_run": True})
    assert preview.status_code == 200
    assert preview.get_json()["success_count"] == 1
    executed = client.post("/api/action", headers=_headers(app), json={
        **request, "dry_run": False, "preview_token": preview.get_json()["preview_token"],
    })
    assert executed.status_code == 200, executed.get_json()
    assert executed.get_json()["success_count"] == 1
    assert original.exists() and library_copy.exists()
    assert not incoming.exists()
    assert list(destination.rglob("incoming.png"))


def test_overlapping_roots_keep_protection_and_do_not_duplicate_inventory(tmp_path: Path) -> None:
    original = _image(tmp_path / "media" / "library" / "original.png")
    incoming = _image(tmp_path / "media" / "incoming.png")
    result = _scan(tmp_path / "media", [str(original.parent), str(original.parent)])
    assert len(result.files) == 2
    assert {m.path for m in result.files if m.protected} == {str(original)}
    assert effective_selected_paths(result.groups) == [str(incoming)]
    assert _scan(original.parent, [str(original.parent)]).groups == []


def test_protection_matches_filesystem_identity_on_case_insensitive_volumes(tmp_path: Path) -> None:
    library = tmp_path / "Library"
    _image(library / "one.png")
    _image(library / "two.png")
    alias = tmp_path / "library"
    if not alias.exists():
        pytest.skip("requires a case-insensitive filesystem")
    result = _scan(tmp_path, [str(alias)])
    assert all(member.protected for member in result.files)
    assert effective_selected_paths(result.groups) == []


def test_protection_survives_saved_review_and_blocks_direct_candidate_actions(
    tmp_path: Path, make_app,
) -> None:
    original = _image(tmp_path / "library" / "original.png")
    incoming = _image(tmp_path / "inbox" / "incoming.png")
    result = _scan(incoming.parent, [str(original.parent)])
    save_review_session(result, tmp_path / "review.json")
    restored = load_review_session(tmp_path / "review.json").result
    assert restored is not None
    assert restored.protected_folders == [str(original.parent)]
    assert {m.path for m in restored.files if m.protected} == {str(original)}
    app = make_app()
    client = app.test_client()
    response = client.post("/api/review-session/resume", json={}, headers=_headers(app))
    assert response.status_code == 200
    all_files = _groups(client, "all_files")
    group = next(g for g in all_files if any(m["path"] == str(original) for m in g["members"]))
    request = {"scan_id": _scan_id(client), "group_id": group["id"], "path": str(original)}
    for dry_run in (True, False):
        blocked = client.post("/api/review-candidate/delete", headers=_headers(app),
                              json={**request, "dry_run": dry_run})
        assert blocked.status_code == 400
        assert "protected" in blocked.get_json()["error"]
    blocked = client.post("/api/selection", headers=_headers(app), json={
        "scan_id": _scan_id(client), "group_id": group["id"],
        "decision_path": str(original), "decision_remove": True,
    })
    assert blocked.status_code == 400
    assert original.exists() and incoming.exists()


def test_named_jobs_retain_separate_reviews_across_restart(tmp_path: Path, make_app) -> None:
    first = _image(tmp_path / "first" / "a.png")
    _image(first.parent / "b.png")
    second = _image(tmp_path / "second" / "c.png", (180, 20, 10))
    _image(second.parent / "d.png", (180, 20, 10))
    app = make_app()
    client = app.test_client()
    first_id = _save_job(client, app, "First", _settings(first.parent))
    second_id = _save_job(client, app, "Second", _settings(second.parent))
    _run_job(client, app, first_id)
    (first_group,) = _groups(client)
    response = client.post("/api/selection", headers=_headers(app), json={
        "scan_id": _scan_id(client), "group_id": first_group["id"], "selected": [],
    })
    assert response.status_code == 200
    # Wait for the same debounced save the browser uses before switching jobs.
    store = JobStore(tmp_path / "review.json")
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        saved = load_review_session(store.session_path(first_id)).result
        if saved and not effective_selected_paths(saved.groups):
            break
        time.sleep(0.01)
    else:
        pytest.fail("first job selections were not saved")
    _run_job(client, app, second_id)
    assert all(str(second.parent) in m["path"] for g in _groups(client) for m in g["members"])
    restarted = make_app()
    client = restarted.test_client()
    for job_id, root, selected in ((first_id, first.parent, []), (second_id, second.parent, None)):
        response = client.post("/api/review-session/resume", json={"job_id": job_id},
                               headers=_headers(restarted))
        assert response.status_code == 200
        (group,) = _groups(client)
        assert all(Path(m["path"]).parent == root for m in group["members"])
        if selected is not None:
            assert group["selected_for_removal"] == selected
        else:
            assert len(group["selected_for_removal"]) == 1


def test_new_arrivals_include_existing_protected_keeper_then_clear_when_unchanged(
    tmp_path: Path, make_app,
) -> None:
    original = _image(tmp_path / "library" / "original.png")
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    app = make_app()
    client = app.test_client()
    job_id = _save_job(client, app, "Imports", _settings(inbox, [str(original.parent)]))
    _run_job(client, app, job_id)
    assert _groups(client) == []
    incoming = _image(inbox / "incoming.png")
    status = _run_job(client, app, job_id, new_only=True)
    assert "1 new or changed files" in status["progress"]["message"]
    (group,) = _groups(client)
    assert {m["path"] for m in group["members"]} == {str(original), str(incoming)}
    assert group["suggested_keep"] == str(original)
    assert group["selected_for_removal"] == [str(incoming)]
    status = _run_job(client, app, job_id, new_only=True)
    assert "0 new or changed files" in status["progress"]["message"]
    assert _groups(client) == []
    assert _groups(client, "all_files") == []
    assert original.exists() and incoming.exists()


def test_new_arrivals_retain_full_duplicate_group_but_filter_independent_candidates(
    tmp_path: Path,
) -> None:
    old = _image(tmp_path / "old.png")
    baseline_result = _scan(tmp_path)
    baseline = {r.path: file_identity(r) for r in baseline_result.files}
    new = _image(tmp_path / "new.png")
    result = run_scan([tmp_path], similar=False, use_cache=False, find_low_resolution=True,
                      random_review_count=50)
    assert focus_new_arrivals(result, baseline) == 1
    (exact,) = [g for g in result.groups if g.kind == GroupKind.EXACT]
    assert {m.path for m in exact.members} == {str(old), str(new)}
    independent = [g for g in result.groups if g.kind in
                   (GroupKind.LOW_RESOLUTION, GroupKind.RANDOM_REVIEW)]
    assert independent
    assert all({m.path for m in g.members} == {str(new)} for g in independent)


@pytest.mark.parametrize("bad_id", ["../review", "a" * 31, "g" * 32, [], 123])
def test_invalid_job_ids_are_rejected_without_touching_files(
    tmp_path: Path, make_app, bad_id,
) -> None:
    original = _image(tmp_path / "media" / "original.png")
    app = make_app()
    client = app.test_client()
    for route, payload in (
        ("/api/jobs", {"id": bad_id, "name": "Invalid", "settings": _settings(original.parent)}),
        ("/api/jobs/delete", {"id": bad_id}),
        ("/api/jobs/monitor", {"id": bad_id, "enabled": True}),
        ("/api/scan", {"job_id": bad_id, **_settings(original.parent)}),
        ("/api/review-session/resume", {"job_id": bad_id}),
    ):
        response = client.post(route, json=payload, headers=_headers(app))
        assert response.status_code in (400, 404), (route, response.status_code, response.get_json())
    assert original.exists()


def test_deleting_job_removes_saved_review_and_leaves_media(tmp_path: Path, make_app) -> None:
    original = _image(tmp_path / "media" / "a.png")
    copy = _image(original.parent / "b.png")
    app = make_app()
    client = app.test_client()
    job_id = _save_job(client, app, "Delete metadata only", _settings(original.parent))
    _run_job(client, app, job_id)
    store = JobStore(tmp_path / "review.json")
    assert store.session_path(job_id).exists()
    response = client.post("/api/jobs/delete", json={"id": job_id}, headers=_headers(app))
    assert response.status_code == 200
    assert client.get("/api/jobs").get_json()["jobs"] == []
    assert not store.session_path(job_id).exists()
    assert original.exists() and copy.exists()
    assert json.loads((tmp_path / "review.json").read_text())["result"]["job_id"] is None


def test_deleting_job_before_resuming_does_not_leave_a_dangling_global_review(
    tmp_path: Path, make_app,
) -> None:
    original = _image(tmp_path / "media" / "a.png")
    copy = _image(original.parent / "b.png")
    app = make_app()
    client = app.test_client()
    job_id = _save_job(client, app, "Imports", _settings(original.parent))
    _run_job(client, app, job_id)
    restarted = make_app()
    response = restarted.test_client().post(
        "/api/jobs/delete", json={"id": job_id}, headers=_headers(restarted),
    )
    assert response.status_code == 200
    saved = load_review_session(tmp_path / "review.json").result
    assert saved is None or saved.job_id is None
    assert original.exists() and copy.exists()


def test_new_only_requires_baseline_and_settings_changes_invalidate_it(
    tmp_path: Path, make_app,
) -> None:
    original = _image(tmp_path / "first" / "a.png")
    second = _image(tmp_path / "second" / "b.png")
    app = make_app()
    client = app.test_client()
    job_id = _save_job(client, app, "Imports", _settings(original.parent))
    request = {"job_id": job_id, "new_only": True}
    assert client.post("/api/scan", json=request, headers=_headers(app)).status_code == 400
    _run_job(client, app, job_id)
    response = client.post("/api/jobs", headers=_headers(app), json={
        "id": job_id, "name": "Imports", "settings": _settings(second.parent),
    })
    assert response.status_code == 200
    assert client.post("/api/scan", json=request, headers=_headers(app)).status_code == 400


def test_new_only_cannot_apply_an_existing_baseline_to_different_folders(
    tmp_path: Path, make_app,
) -> None:
    original = _image(tmp_path / "first" / "a.png")
    second = _image(tmp_path / "second" / "b.png")
    app = make_app()
    client = app.test_client()
    job_id = _save_job(client, app, "Imports", _settings(original.parent))
    _run_job(client, app, job_id)
    response = client.post("/api/scan", headers=_headers(app), json={
        "job_id": job_id, "new_only": True, "paths": [str(second.parent)],
    })
    assert response.status_code == 400


@pytest.mark.parametrize("next_action", ["scan", "resume"])
def test_switching_jobs_flushes_pending_review_decisions(
    tmp_path: Path, make_app, monkeypatch, next_action,
) -> None:
    # Exercise the large-review debounce without creating thousands of files.
    monkeypatch.setattr(web, "PERSIST_DEBOUNCE_MIN_GROUPS", 1)
    monkeypatch.setattr(web, "PERSIST_DEBOUNCE_SECONDS", 30)
    first = _image(tmp_path / "first" / "a.png")
    _image(first.parent / "b.png")
    second = _image(tmp_path / "second" / "c.png", (180, 20, 10))
    _image(second.parent / "d.png", (180, 20, 10))
    app = make_app()
    client = app.test_client()
    first_id = _save_job(client, app, "First", _settings(first.parent))
    second_id = _save_job(client, app, "Second", _settings(second.parent))
    _run_job(client, app, second_id)
    _run_job(client, app, first_id)
    (group,) = _groups(client)
    response = client.post("/api/selection", headers=_headers(app), json={
        "scan_id": _scan_id(client), "group_id": group["id"], "selected": [],
    })
    assert response.status_code == 200
    if next_action == "scan":
        _run_job(client, app, second_id)
    else:
        response = client.post("/api/review-session/resume", json={"job_id": second_id},
                               headers=_headers(app))
        assert response.status_code == 200
    saved = load_review_session(JobStore(tmp_path / "review.json").session_path(first_id)).result
    assert saved is not None
    assert effective_selected_paths(saved.groups) == []


def test_job_store_splits_baseline_file_supports_legacy_and_skips_failed_files(
    tmp_path: Path,
) -> None:
    from dedupe.models import FileRecord, MediaType

    root = tmp_path / "photos"
    root.mkdir()
    good_path = _image(root / "good.png")
    bad_path = _image(root / "bad.png")
    store = JobStore(tmp_path / "review.json")
    job = store.save("Daily", _settings(root))
    job_id = job["id"]

    good_rec = FileRecord(
        path=str(good_path.resolve()),
        size=good_path.stat().st_size,
        mtime=good_path.stat().st_mtime,
        media_type=MediaType.IMAGE,
        extension=".png",
    )
    bad_rec = FileRecord(
        path=str(bad_path.resolve()),
        size=bad_path.stat().st_size,
        mtime=bad_path.stat().st_mtime,
        media_type=MediaType.IMAGE,
        extension=".png",
        error="image hash failed: corrupt frame",
    )
    scan_res = ScanResult(
        roots=[str(root.resolve())],
        files=[good_rec, bad_rec],
        groups=[],
        errors=[bad_rec.error],
        job_id=job_id,
        scan_settings=_settings(root),
    )
    store.finish_scan(scan_res)

    meta_raw = json.loads(store._path(job_id).read_text())
    assert "baseline" not in meta_raw
    assert store.baseline_path(job_id).is_file()

    # Job listing must stay compact without loading baseline dictionaries.
    listed = store.list()
    assert len(listed) == 1
    assert "baseline" not in listed[0]

    # Loaded job merges the external baseline cleanly and excluded the failed record.
    loaded = store.get(job_id)
    assert set(loaded["baseline"]) == {good_rec.path}

    # Legacy inline baseline inside {job_id}.json still reads cleanly.
    store.baseline_path(job_id).unlink()
    meta_raw["baseline"] = {good_rec.path: file_identity(good_rec)}
    store._path(job_id).write_text(json.dumps(meta_raw))
    assert set(store.get(job_id)["baseline"]) == {good_rec.path}

    # Removing the job deletes both metadata and external baseline files.
    store.save("Daily", _settings(root), job_id=job_id)
    store.finish_scan(scan_res)
    store.remove(job_id)
    assert not store._path(job_id).exists()
    assert not store.baseline_path(job_id).exists()


def test_focus_new_arrivals_preserves_multi_member_sets_and_excludes_protected_independent(
    tmp_path: Path,
) -> None:
    from dedupe.models import DuplicateGroup, FileRecord, MediaType

    def make_rec(name: str, *, protected: bool = False) -> FileRecord:
        p = _image(tmp_path / name)
        st = p.stat()
        return FileRecord(
            path=str(p.resolve()),
            size=st.st_size,
            mtime=st.st_mtime,
            media_type=MediaType.IMAGE,
            extension=".png",
            device=st.st_dev,
            inode=st.st_ino,
            mtime_ns=st.st_mtime_ns,
            ctime_ns=st.st_ctime_ns,
            protected=protected,
        )

    old = make_rec("old.png")
    old2 = make_rec("old2.png")
    arrival = make_rec("new.png")
    prot_arrival = make_rec("prot_new.png", protected=True)
    baseline = {old.path: file_identity(old), old2.path: file_identity(old2)}

    result = ScanResult(
        roots=[str(tmp_path.resolve())],
        files=[old, old2, arrival, prot_arrival],
        groups=[
            DuplicateGroup(
                id="all-files",
                kind=GroupKind.ALL_FILES,
                media_type=MediaType.IMAGE,
                members=[old, arrival],
            ),
            DuplicateGroup(
                id="set-touching-arrival",
                kind=GroupKind.SETS,
                media_type=MediaType.IMAGE,
                members=[old, arrival],
            ),
            DuplicateGroup(
                id="set-old-only",
                kind=GroupKind.SETS,
                media_type=MediaType.IMAGE,
                members=[old, old2],
            ),
            DuplicateGroup(
                id="lowres",
                kind=GroupKind.LOW_RESOLUTION,
                media_type=MediaType.IMAGE,
                members=[old, arrival, prot_arrival],
                selected_for_removal=[old.path, arrival.path, prot_arrival.path],
            ),
            DuplicateGroup(
                id="exact",
                kind=GroupKind.EXACT,
                media_type=MediaType.IMAGE,
                members=[prot_arrival, arrival],
                suggested_keep=prot_arrival.path,
                selected_for_removal=[arrival.path],
            ),
        ],
    )

    arrivals_count = focus_new_arrivals(result, baseline)
    assert arrivals_count == 2
    by_id = {g.id: g for g in result.groups}
    assert "all-files" not in by_id
    assert "set-old-only" not in by_id
    assert {m.path for m in by_id["set-touching-arrival"].members} == {old.path, arrival.path}
    assert [m.path for m in by_id["lowres"].members] == [arrival.path]
    assert {m.path for m in by_id["exact"].members} == {prot_arrival.path, arrival.path}


def test_new_arrivals_scan_passes_baseline_to_engine(tmp_path: Path, make_app, monkeypatch) -> None:
    inbox = tmp_path / "inbox"
    _image(inbox / "original.png")
    app = make_app()
    client = app.test_client()
    job_id = _save_job(client, app, "Imports", _settings(inbox))
    calls = []
    real_run_scan = web.run_scan

    def spy_run_scan(*args, **kwargs):
        calls.append(kwargs)
        return real_run_scan(*args, **kwargs)

    monkeypatch.setattr(web, "run_scan", spy_run_scan)
    _run_job(client, app, job_id)
    _run_job(client, app, job_id, new_only=True)

    assert len(calls) == 2
    assert calls[1]["new_only"] is True
    stored = JobStore(tmp_path / "review.json").get(job_id)
    assert calls[1]["baseline"] == stored["baseline"]


def test_monitor_requires_a_baseline_and_can_be_disabled(tmp_path: Path, make_app) -> None:
    inbox = tmp_path / "inbox"
    _image(inbox / "original.png")
    app = make_app()
    client = app.test_client()
    job_id = _save_job(client, app, "Imports", _settings(inbox))

    response = client.post("/api/jobs/monitor", json={"id": job_id, "enabled": True},
                           headers=_headers(app))
    assert response.status_code == 400
    _run_job(client, app, job_id)
    response = client.post("/api/jobs/monitor", json={"id": job_id, "enabled": True},
                           headers=_headers(app))
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["monitor"] is True
    assert response.get_json()["monitor_active"] is True
    assert app.extensions["dedupe_monitor"].running(job_id)

    response = client.post("/api/jobs/monitor", json={"id": job_id, "enabled": False},
                           headers=_headers(app))
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["monitor"] is False
    assert not app.extensions["dedupe_monitor"].running(job_id)


def test_monitor_setting_is_restored_when_the_app_restarts(tmp_path: Path, make_app) -> None:
    inbox = tmp_path / "inbox"
    _image(inbox / "original.png")
    app = make_app()
    client = app.test_client()
    job_id = _save_job(client, app, "Imports", _settings(inbox))
    _run_job(client, app, job_id)
    response = client.post("/api/jobs/monitor", json={"id": job_id, "enabled": True},
                           headers=_headers(app))
    assert response.status_code == 200, response.get_json()
    # Simulate the first backend exiting before the replacement app starts.
    app.extensions["dedupe_monitor"].stop(job_id)

    restarted = make_app()
    assert restarted.extensions["dedupe_monitor"].running(job_id)
    jobs_payload = restarted.test_client().get("/api/jobs").get_json()["jobs"]
    assert jobs_payload[0]["monitor"] is True
    assert jobs_payload[0]["monitor_active"] is True
    restarted.test_client().post(
        "/api/jobs/monitor", json={"id": job_id, "enabled": False}, headers=_headers(restarted)
    )


@pytest.mark.parametrize("disconnect_during_resume", [False, True])
@pytest.mark.parametrize("named_resume", [False, True])
def test_monitor_restores_crop_count_and_keeps_review_on_disconnect(
    tmp_path, make_app, monkeypatch, disconnect_during_resume, named_resume,
):
    inbox = tmp_path / "drive" / "inbox"
    inbox.mkdir(parents=True)
    framed = Image.new("RGB", (320, 240))
    framed.paste(Image.effect_noise((320, 180), 25).convert("RGB"), (0, 30))
    framed.save(inbox / "arrival.png")
    result = run_scan([inbox], find_black_borders=True, similar=False, use_cache=False)
    store = JobStore(tmp_path / "review.json")
    job_id = store.save("Inbox", _settings(inbox))["id"]
    result.job_id = job_id
    store.finish_scan(result)
    store.save_review(result)
    global_review = tmp_path / "review.json"
    save_review_session(result, global_review)
    store.set_monitor(job_id, True)
    saved_bytes = store.session_path(job_id).read_bytes()
    global_bytes = global_review.read_bytes()

    def disconnect():
        inbox.parent.rename(tmp_path / "ejected")

    if not disconnect_during_resume:
        disconnect()
    app = make_app()
    client = app.test_client()
    (job,) = client.get("/api/jobs").get_json()["jobs"]
    assert job["pending_crop_count"] == 1
    assert client.get("/api/status").get_json()["monitors"][job_id]["pending_crop_count"] == 1
    if disconnect_during_resume:
        load = web.load_review_session

        def disconnect_and_load(*args, **kwargs):
            disconnect()
            return load(*args, **kwargs)

        monkeypatch.setattr(web, "load_review_session", disconnect_and_load)
    response = client.post(
        "/api/review-session/resume", json={"job_id": job_id} if named_resume else {},
        headers=_headers(app),
    )
    assert response.status_code == 400
    assert str(inbox) in response.get_json()["error"]
    assert store.session_path(job_id).read_bytes() == saved_bytes
    assert global_review.read_bytes() == global_bytes
    assert client.get("/api/status").get_json()["result_job_id"] is None


@pytest.fixture
def controlled_monitor(tmp_path, make_app, monkeypatch):
    """Deliver watcher batches and timer callbacks in a known order."""
    inbox = tmp_path / "inbox"
    original = _image(inbox / "original.png")
    app = make_app()
    client = app.test_client()
    job_id = _save_job(client, app, "Imports", _settings(inbox))
    _run_job(client, app, job_id)
    service = app.extensions["dedupe_monitor"]
    monkeypatch.setattr(service, "start", lambda job_id, roots, settings: roots)
    timers = []
    start = threading.Timer.start

    def capture(timer):
        if timer.function.__name__ == "_drain_monitor_checks":
            timers.append(timer)
        else:
            start(timer)

    monkeypatch.setattr(threading.Timer, "start", capture)

    def enable(value):
        res = client.post("/api/jobs/monitor", json={"id": job_id, "enabled": value},
                          headers=_headers(app))
        assert res.status_code == 200, res.get_json()

    def changed(path):
        service.on_change(job_id, MonitorChange(paths={str(path)}))

    def fire_next():
        timer = timers.pop(0)
        timer.function(*timer.args)

    return app, client, original, enable, changed, fire_next


def _wait_for_arrival_group(client, arrival):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not client.get("/api/status").get_json()["scanning"]:
            for group in _groups(client):
                if str(arrival) in {m["path"] for m in group["members"]}:
                    return
        time.sleep(0.01)
    pytest.fail(f"The monitor missed the arrival {arrival}")


def test_file_event_keeps_startup_catchup(controlled_monitor):
    _app, client, original, enable, changed, fire_next = controlled_monitor
    arrival = _image(original.with_name("arrived-while-closed.png"))
    enable(True)
    changed(original)
    fire_next()
    _wait_for_arrival_group(client, arrival)


@pytest.mark.parametrize("parallel_streams", [False, True])
def test_monitor_surfaces_crops_for_arrivals_with_manual_crops_off(
    controlled_monitor, tmp_path, parallel_streams,
):
    app, client, original, enable, changed, fire_next = controlled_monitor
    other = tmp_path / "second"
    other.mkdir()
    job_id = client.get("/api/jobs").get_json()["jobs"][0]["id"]
    settings = {
        "paths": [str(original.parent), str(other)],
        "parallel_streams": parallel_streams,
        "find_black_borders": False,
        "crop_aggressiveness": "conservative",
    }
    protected = tmp_path / "library"
    if not parallel_streams:
        protected.mkdir()
        settings["protected_folders"] = [str(protected)]
    framed = Image.new("RGB", (320, 240))
    framed.paste(Image.effect_noise((320, 180), 25).convert("RGB"), (0, 30))
    framed.save(other / "before-monitor.png")
    _run_job(client, app, job_id, **settings)
    assert not _groups(client, "crop")
    enable(True)
    fire_next()

    state = app.extensions["dedupe_state"]
    arrival = other / "new.png"
    if not parallel_streams:
        framed.save(protected / "reference.png")
    for path in (original, arrival):
        framed.save(path)
        original_bytes = path.read_bytes()
        changed(path)
        with state["events"]:
            assert state["events"].wait_for(lambda: not state["scanning"], 10)
        assert path.read_bytes() == original_bytes

    groups = _groups(client, "crop")
    assert {member["path"] for group in groups for member in group["members"]} == {
        str(original), str(arrival),
    }
    assert all(
        member["crop_level"] == "conservative" and member["crop_state"] == "pending"
        for group in groups for member in group["members"]
    )
    if parallel_streams:
        assert {g["root"]: [m["path"] for m in g["members"]] for g in groups} == {
            str(original.parent): [str(original)], str(other): [str(arrival)],
        }
    saved = client.get("/api/jobs").get_json()["jobs"][0]
    assert saved["monitor"] and saved["settings"]["find_black_borders"] is False
    framed.save(other / "manual-arrival.png")
    _run_job(client, app, job_id, new_only=True)
    assert not _groups(client, "crop")


def test_busy_retry_keeps_earlier_files_without_inventory(controlled_monitor, monkeypatch):
    app, client, original, enable, changed, fire_next = controlled_monitor
    enable(True)
    fire_next()  # finish startup catch-up
    arrival = _image(original.with_name("arrived-while-busy.png"))
    monkeypatch.setattr(web, "inventory", lambda *a, **kw: pytest.fail("unexpected inventory"))
    state = app.extensions["dedupe_state"]
    state["acting"] = True
    changed(arrival)
    state["acting"] = False
    changed(original)  # an unchanged path arrives before the queued retry
    fire_next()
    _wait_for_arrival_group(client, arrival)


def test_monitor_ignores_media_symlinks_inside_watched_folders(controlled_monitor, tmp_path):
    _app, client, original, enable, changed, fire_next = controlled_monitor
    enable(True)
    fire_next()
    previous_scan = _scan_id(client)
    link = original.with_name("linked.png")
    link.symlink_to(_image(tmp_path / "outside.png"))
    changed(link)
    assert _scan_id(client) == previous_scan


def test_cancelled_catchup_cannot_run_after_reenable(controlled_monitor):
    _app, client, original, enable, _changed, fire_next = controlled_monitor
    arrival = _image(original.with_name("arrival.png"))
    scan_id = _scan_id(client)
    enable(True)
    enable(False)
    enable(True)
    fire_next()  # simulate an old callback already dispatched when stop cancelled it
    assert _scan_id(client) == scan_id
    assert client.get("/api/jobs").get_json()["jobs"][0]["monitor_pending"]
    fire_next()
    _wait_for_arrival_group(client, arrival)


def test_stopping_during_inventory_does_not_start_an_arrival_scan(controlled_monitor, monkeypatch):
    _app, client, original, enable, _changed, fire_next = controlled_monitor
    _image(original.with_name("arrival.png"))
    scan_id = _scan_id(client)
    inventory_started = threading.Event()
    release_inventory = threading.Event()
    inventory = web.inventory

    def blocking_inventory(*args, **kwargs):
        inventory_started.set()
        assert release_inventory.wait(timeout=5)
        return inventory(*args, **kwargs)

    monkeypatch.setattr(web, "inventory", blocking_inventory)
    enable(True)
    check = threading.Thread(target=fire_next)
    check.start()
    try:
        assert inventory_started.wait(timeout=5)
        enable(False)
    finally:
        release_inventory.set()
        check.join(timeout=5)
    assert not check.is_alive()
    assert _scan_id(client) == scan_id
    assert client.get("/api/status").get_json()["monitors"] == {}


@pytest.mark.parametrize("failure", ["missing", "replaced", "cannot_list", "missing_offscreen"])
def test_monitor_keeps_prior_review_if_a_root_fails_during_scan(
    controlled_monitor, tmp_path, monkeypatch, failure,
):
    app, client, original, enable, _changed, fire_next = controlled_monitor
    library = _image(tmp_path / "archive" / "keeper.png").parent
    job_id = client.get("/api/jobs").get_json()["jobs"][0]["id"]
    _run_job(client, app, job_id, protected_folders=[str(library)])
    state = app.extensions["dedupe_state"]
    prior_result = state["result"]
    with state["events"]:
        assert state["events"].wait_for(lambda: state["review_session"].result is prior_result, 5)
    store = JobStore(tmp_path / "review.json")
    baseline_before = store.baseline_path(job_id).read_bytes()
    review_before = store.session_path(job_id).read_bytes()
    if failure == "missing_offscreen":
        # The monitor must load this job's prior review from disk to merge
        # arrivals. Tentative pruning on a missing drive must not be persisted.
        other = _image(tmp_path / "other" / "other.png")
        other_job = _save_job(client, app, "Other", _settings(other.parent))
        _run_job(client, app, other_job)
        prior_result = state["result"]
    undo_before = {"original trash path": "previous item"}
    state["deleted_files"] = undo_before.copy()

    # The scanner can produce a successful but partial inventory if a drive
    # disappears, gets replaced, or stops allowing directory listings.
    affected = original.parent if failure.startswith("missing") else library

    def partial_scan(paths, **kwargs):
        if failure == "cannot_list":
            scandir = web.os.scandir

            def deny_listing(path):
                if path == affected:
                    raise PermissionError("listing denied")
                return scandir(path)

            monkeypatch.setattr(web.os, "scandir", deny_listing)
        else:
            affected.rename(tmp_path / "offline")
            if failure == "replaced":
                affected.mkdir()
        return ScanResult(roots=[str(original.parent)], files=[], groups=[])

    monkeypatch.setattr(web, "run_scan", partial_scan)
    _image(original.with_name("new.png"))
    enable(True)
    fire_next()
    with state["events"]:
        assert state["events"].wait_for(lambda: state["monitors"][job_id]["error"], 5)
    assert str(affected) in state["monitors"][job_id]["error"]
    assert state["result"] is prior_result
    assert state["deleted_files"] == undo_before
    assert store.baseline_path(job_id).read_bytes() == baseline_before
    assert store.session_path(job_id).read_bytes() == review_before


def test_manual_scan_with_changed_settings_clears_runtime_monitor(controlled_monitor):
    app, client, _original, enable, _changed, fire_next = controlled_monitor
    enable(True)
    job_id = client.get("/api/jobs").get_json()["jobs"][0]["id"]
    _run_job(client, app, job_id, include_hidden=True)
    fire_next()  # the previous monitor's timer may have already dispatched
    assert client.get("/api/status").get_json()["monitors"] == {}
    assert not client.get("/api/jobs").get_json()["jobs"][0]["monitor"]


def test_idle_event_stream_reports_monitor_enable_and_stop(controlled_monitor):
    _app, client, _original, enable, _changed, _fire_next = controlled_monitor
    with client.get("/api/events", buffered=False) as response:
        stream = iter(response.response)

        def next_monitors():
            packet = next(stream).decode()
            status = next(event for event in packet.split("\n\n") if event.startswith("event: status"))
            return json.loads(status.split("\ndata: ", 1)[1])["monitors"]

        assert next_monitors() == {}
        enable(True)
        assert next(iter(next_monitors().values()))["pending"]
        enable(False)
        assert next_monitors() == {}


def test_monitor_scans_media_changes_automatically(tmp_path: Path, make_app, monkeypatch) -> None:
    monkeypatch.setattr(web, "MONITOR_DEBOUNCE_SECONDS", 0.05)
    monkeypatch.setattr(web, "MONITOR_BUSY_RETRY_SECONDS", 0.05)
    inbox = tmp_path / "inbox"
    original = _image(inbox / "original.png")
    app = make_app()
    client = app.test_client()
    job_id = _save_job(client, app, "Imports", _settings(inbox))
    _run_job(client, app, job_id)
    checks = []
    real_inventory = web.inventory

    def counting_inventory(*args, **kwargs):
        records = real_inventory(*args, **kwargs)
        checks.append(len(records))
        return records

    monkeypatch.setattr(web, "inventory", counting_inventory)
    response = client.post("/api/jobs/monitor", json={"id": job_id, "enabled": True},
                           headers=_headers(app))
    assert response.status_code == 200, response.get_json()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        payload = client.get("/api/jobs").get_json()["jobs"][0]
        if payload.get("monitor_last_scan_at"):
            break
        time.sleep(0.02)
    assert payload.get("monitor_last_scan_at")
    assert checks == [1]
    checks.clear()

    arrival = inbox / "arrival.png"
    arrival.write_bytes(original.read_bytes())
    deadline = time.monotonic() + 6
    seen_done = False
    while time.monotonic() < deadline:
        status = client.get("/api/status").get_json()
        if not status["scanning"] and "1 new or changed files" in status["progress"]["message"]:
            seen_done = True
            break
        time.sleep(0.02)
    assert seen_done, client.get("/api/status").get_json()
    (group,) = _groups(client)
    assert {m["path"] for m in group["members"]} == {str(original), str(arrival)}
    # A file-only arrival is verified from the event path and file identity;
    # the precheck does not inventory every file in the watched folder again.
    assert checks == []

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "folder-arrival.png").write_bytes(original.read_bytes())
    # Moving a populated directory into the watch reports a directory event
    # whose contents cannot be checked one file at a time.
    outside.rename(inbox / "directory-arrival")
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        status = client.get("/api/status").get_json()
        if (
            not status["scanning"]
            and "1 new or changed files" in status["progress"]["message"]
            and checks
        ):
            break
        time.sleep(0.02)
    else:
        pytest.fail(f"directory arrival did not finish: {client.get('/api/status').get_json()}")
    # Directory creation/moves can hide many nested arrivals, so those events
    # deliberately keep the broader inventory fallback.
    assert checks

    client.post("/api/jobs/monitor", json={"id": job_id, "enabled": False}, headers=_headers(app))


def test_monitor_preserves_unfinished_review_and_merges_arrival_group(
    tmp_path: Path, make_app, monkeypatch
) -> None:
    monkeypatch.setattr(web, "MONITOR_DEBOUNCE_SECONDS", 0.05)
    monkeypatch.setattr(web, "MONITOR_BUSY_RETRY_SECONDS", 0.05)
    inbox = tmp_path / "inbox"
    first = _image(inbox / "first.png")
    second = _image(inbox / "second.png")
    app = make_app()
    client = app.test_client()
    job_id = _save_job(client, app, "Imports", _settings(inbox))
    _run_job(client, app, job_id)
    (group,) = _groups(client)
    assert {m["path"] for m in group["members"]} == {str(first), str(second)}

    response = client.post("/api/jobs/monitor", json={"id": job_id, "enabled": True},
                           headers=_headers(app))
    assert response.status_code == 200, response.get_json()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        payload = client.get("/api/jobs").get_json()["jobs"][0]
        if payload.get("monitor_last_scan_at"):
            break
        time.sleep(0.02)
    assert payload.get("monitor_last_scan_at")
    (group,) = _groups(client)
    assert {m["path"] for m in group["members"]} == {str(first), str(second)}

    third = _image(inbox / "third.png")
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        status = client.get("/api/status").get_json()
        if not status["scanning"] and "1 new or changed files" in status["progress"]["message"]:
            break
        time.sleep(0.02)
    else:
        pytest.fail(f"monitor scan did not finish: {client.get('/api/status').get_json()}")
    (group,) = _groups(client)
    assert {m["path"] for m in group["members"]} == {str(first), str(second), str(third)}
    client.post("/api/jobs/monitor", json={"id": job_id, "enabled": False}, headers=_headers(app))


def test_monitor_waits_instead_of_scanning_when_a_folder_is_missing(
    tmp_path: Path, make_app, monkeypatch
) -> None:
    monkeypatch.setattr(web, "MONITOR_DEBOUNCE_SECONDS", 0.05)
    monkeypatch.setattr(web, "MONITOR_BUSY_RETRY_SECONDS", 0.05)
    inbox = tmp_path / "inbox"
    side = tmp_path / "side"
    _image(inbox / "one.png")
    _image(side / "two.png")
    settings = _settings(inbox)
    settings["paths"].append(str(side))
    app = make_app()
    client = app.test_client()
    job_id = _save_job(client, app, "Imports", settings)
    _run_job(client, app, job_id)
    response = client.post("/api/jobs/monitor", json={"id": job_id, "enabled": True},
                           headers=_headers(app))
    assert response.status_code == 200, response.get_json()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        payload = client.get("/api/jobs").get_json()["jobs"][0]
        if payload.get("monitor_last_scan_at"):
            break
        time.sleep(0.02)
    assert payload.get("monitor_last_scan_at")

    moved = tmp_path / "side-away"
    side.rename(moved)
    app.extensions["dedupe_monitor"].on_change(job_id)

    payload = client.get("/api/jobs").get_json()["jobs"][0]
    assert "Waiting for missing folder" in payload["monitor_error"]
    assert str(side) in payload["monitor_error"]
    assert not client.get("/api/status").get_json()["scanning"]
    client.post("/api/jobs/monitor", json={"id": job_id, "enabled": False}, headers=_headers(app))


def test_monitor_recovery_after_missing_drive_marks_runtime_active(
    tmp_path: Path, make_app, monkeypatch
) -> None:
    monkeypatch.setattr(web, "MONITOR_DEBOUNCE_SECONDS", 0.05)
    monkeypatch.setattr(web, "MONITOR_BUSY_RETRY_SECONDS", 0.05)
    drive = tmp_path / "drive"
    inbox = drive / "inbox"
    _image(inbox / "one.png")
    store = JobStore(tmp_path / "review.json")
    job = store.save("Drive", _settings(inbox))
    result = _scan(inbox)
    result.job_id = job["id"]
    store.finish_scan(result)
    store.set_monitor(job["id"], True)

    moved = tmp_path / "drive-away"
    drive.rename(moved)
    app = make_app()
    client = app.test_client()
    payload = client.get("/api/jobs").get_json()["jobs"][0]
    assert payload["monitor"] is True
    assert payload["monitor_active"] is False
    assert "No existing folders" in payload["monitor_error"]

    moved.rename(drive)
    app.extensions["dedupe_monitor"].refresh(job["id"])
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        payload = client.get("/api/jobs").get_json()["jobs"][0]
        if payload.get("monitor_last_scan_at"):
            break
        time.sleep(0.02)
    assert payload.get("monitor_last_scan_at")
    assert payload["monitor_active"] is True
    assert payload["monitor_error"] is None


def test_monitor_leaves_review_and_undo_alone_after_in_app_delete(
    tmp_path: Path, make_app, monkeypatch
) -> None:
    """The app's own Trash and undo raise folder events but add nothing new."""
    from PIL import ImageDraw

    from dedupe import actions as actions_module

    monkeypatch.setattr(web, "MONITOR_DEBOUNCE_SECONDS", 0.05)
    monkeypatch.setattr(web, "MONITOR_BUSY_RETRY_SECONDS", 0.05)
    trash = tmp_path / "trash"

    def fake_send_to_trash(src: Path, batch=None) -> Path:
        trash.mkdir(exist_ok=True)
        target = trash / src.name
        src.rename(target)
        return target

    monkeypatch.setattr(actions_module, "_send_to_trash", fake_send_to_trash)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    base = Image.new("RGB", (512, 512), (240, 240, 240))
    draw = ImageDraw.Draw(base)
    draw.ellipse((60, 80, 300, 420), fill=(200, 30, 30))
    draw.rectangle((280, 40, 480, 200), fill=(20, 60, 180))
    draw.polygon([(100, 480), (400, 300), (500, 500)], fill=(10, 150, 60))
    base.save(inbox / "a.png")
    base.resize((400, 400)).save(inbox / "b.png")
    base.resize((300, 300)).save(inbox / "c.png")
    app = make_app()
    client = app.test_client()
    job_id = _save_job(client, app, "Imports", {**_settings(inbox), "similar": True})
    _run_job(client, app, job_id)
    (group,) = _groups(client, "similar")
    scan_id = _scan_id(client)
    response = client.post("/api/jobs/monitor", json={"id": job_id, "enabled": True},
                           headers=_headers(app))
    assert response.status_code == 200, response.get_json()
    state = app.extensions["dedupe_state"]
    checks = []
    real_inventory = web.inventory

    def counting_inventory(*args, **kwargs):
        records = real_inventory(*args, **kwargs)
        checks.append(len(records))
        return records

    monkeypatch.setattr(web, "inventory", counting_inventory)

    def wait_for_check(expected_files: int) -> None:
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            if expected_files in checks:
                # Let the check that saw this inventory finish deciding.
                time.sleep(0.3)
                return
            time.sleep(0.02)
        pytest.fail(f"monitor never checked the folder: {checks}")

    def wait_for_monitor_event(previous: str | None = None) -> str:
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            payload = client.get("/api/jobs").get_json()["jobs"][0]
            current = payload.get("monitor_last_event_at")
            if current and current != previous:
                return current
            time.sleep(0.02)
        pytest.fail("monitor never saw the folder event")

    wait_for_check(3)  # the catch-up pass after enabling
    assert _scan_id(client) == scan_id

    victim = group["members"][0]["path"]
    deleted = client.post("/api/review-candidate/delete", headers=_headers(app), json={
        "scan_id": scan_id, "group_id": group["id"], "path": victim, "dry_run": False,
    })
    assert deleted.status_code == 200, deleted.get_json()
    delete_event_at = wait_for_monitor_event()
    time.sleep(0.3)
    # The deletion event was file-only, so the monitor checked that file's
    # identity directly instead of inventorying the whole watched folder.
    assert checks == [3]
    status = client.get("/api/status").get_json()
    assert status["scan_id"] == scan_id
    assert status["trash_undo_cleared"] == 0
    assert victim in state["deleted_files"]

    restored = client.post("/api/review-candidate/undo", headers=_headers(app), json={
        "scan_id": scan_id, "group_id": group["id"], "path": victim,
    })
    assert restored.status_code == 200, restored.get_json()
    assert Path(victim).exists()
    wait_for_monitor_event(delete_event_at)
    time.sleep(0.3)
    assert checks == [3]
    assert _scan_id(client) == scan_id
    (group,) = _groups(client, "similar")
    assert len(group["members"]) == 3
    client.post("/api/jobs/monitor", json={"id": job_id, "enabled": False}, headers=_headers(app))
