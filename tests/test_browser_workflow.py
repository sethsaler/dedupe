"""Critical browser workflow against a real loopback Flask server."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import pytest
from PIL import Image
from playwright.sync_api import expect
from werkzeug.serving import make_server

from dedupe import actions as actions_module
from dedupe.grouping import build_groups, build_no_human_groups
from dedupe.human_detection import human_detection_signature
from dedupe.models import FileRecord, GroupKind, MediaType, ReviewGroup, ScanResult
from dedupe.web.app import create_app


@pytest.fixture(autouse=True)
def _pin_single_group_similar_view(request) -> None:
    """The Similar tab opens on the board by default. Workflows written for
    the sidebar + single-group detail pin the swipe deck (a test may still
    switch to the list, which persists as usual); board tests opt out with
    ``@pytest.mark.similar_board``."""
    if "page" not in request.fixturenames or request.node.get_closest_marker("similar_board"):
        return
    request.getfixturevalue("page").add_init_script(
        "try { if (!localStorage.getItem('dedupe.similarView'))"
        " localStorage.setItem('dedupe.similarView', 'swipe'); } catch (e) {}"
    )


@pytest.fixture
def live_dedupe_server(tmp_path: Path):
    """Serve an isolated review session and always stop its server thread."""
    app = create_app(review_session_path=tmp_path / "review.json")
    app.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hash-cache.sqlite3")
    server = make_server("127.0.0.1", 0, app, threaded=True)
    # Poll requests must not make server_close wait for a keep-alive timeout.
    server.daemon_threads = True
    server.block_on_close = False
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}"
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            assert response.status == 200
        yield url
    finally:
        monitor = app.extensions.get("dedupe_monitor")
        if monitor:
            monitor.stop_all()
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
        assert not thread.is_alive()


@pytest.fixture
def duplicate_images(tmp_path: Path) -> Path:
    media = tmp_path / "media"
    media.mkdir()
    first = media / "keeper.png"
    Image.new("RGB", (48, 32), (25, 100, 180)).save(first)
    shutil.copyfile(first, media / "duplicate.png")
    return media


def _disable_exact_detection(page) -> None:
    """Scan only for similar matches, so byte-identical fixtures form no exact group."""
    page.locator("#optExact").uncheck(force=True)


@pytest.mark.e2e
def test_local_review_workflow(page, live_dedupe_server: str, duplicate_images: Path) -> None:
    page_errors: list[str] = []
    console_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    page.on(
        "console",
        lambda message: console_errors.append(message.text) if message.type == "error" else None,
    )

    # The app polls status continuously, so network-idle is intentionally not a readiness signal.
    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    assert page.title() == "Dedupe — Media Duplicate Finder"

    # Start the actual scanner through the UI, without opening a native picker.
    page.locator("#paths").fill(str(duplicate_images))
    page.locator("#btnScan").click()
    # The setup form folds into its slim bar so the results get the screen.
    expect(page.locator("#scanPanel")).to_have_class("scan-panel collapsed")
    assert page.locator("#scanCollapse").get_attribute("aria-expanded") == "false"
    assert page.locator("#scanCollapsePaths").inner_text() == str(duplicate_images)
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)
    page.locator("#toast").filter(has_text="Done").wait_for(state="visible")
    page.locator(".group-item").first.click()
    page.locator("#members .card").first.wait_for(state="visible")

    # The default exact-match recommendation removes one file and always keeps one.
    assert page.locator("#members .card").count() == 2
    assert page.locator("#members .card.selected").count() == 1
    assert page.locator("#members .card.keep").count() == 1
    assert page.locator("#members .sel-cb:checked").count() == 1

    # Focused reviews letterbox within a viewport-sized stage rather than
    # resizing the stage to each original's aspect ratio.
    page.wait_for_function(
        """() => {
          const wrap = document.querySelector("#members .thumb-wrap");
          if (!wrap) return false;
          const box = wrap.getBoundingClientRect();
          return box.width > 0 && box.height > 0
            && getComputedStyle(wrap.querySelector('img')).objectFit === 'contain';
        }"""
    )

    page.locator("#members .thumb-wrap").first.click()
    page.locator("#lightbox").wait_for(state="visible")
    page.locator("#lbClose").click()
    page.locator("#lightbox").wait_for(state="hidden")

    # Search and category filtering both update the browser-rendered group list.
    # (Search input is debounced; to_have_count auto-retries until it applies.)
    page.locator("#resultSearch").fill("does-not-exist")
    expect(page.locator(".group-item")).to_have_count(0)
    page.locator("#resultSearch").fill("duplicate.png")
    # Quick cleanup returns Exact plus the All-Files browse group.
    expect(page.locator(".group-item")).to_have_count(2)
    page.get_by_role("tab", name="Exact 1").click()
    expect(page.locator(".group-item")).to_have_count(1)
    assert page.locator(".group-item").count() == 1

    # Opening the exact-match action verifies the selection but cannot move either fixture
    # unless the user confirms.
    page.locator("#btnTrashExact").click()
    page.locator("#modalBackdrop").wait_for(state="visible")
    page.locator("#modalCancel").click()
    page.locator("#modalBackdrop").wait_for(state="hidden")
    assert sorted(path.name for path in duplicate_images.iterdir()) == [
        "duplicate.png",
        "keeper.png",
    ]
    assert page_errors == []
    assert console_errors == []


@pytest.mark.e2e
def test_saved_job_monitor_control_enables_and_disables(
    page, live_dedupe_server: str, duplicate_images: Path,
) -> None:
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    page.goto(live_dedupe_server, wait_until="domcontentloaded")

    page.locator("#paths").fill(str(duplicate_images))
    page.locator("#cleanupJobName").fill("Inbox watch")
    page.locator("#btnSaveJob").click()
    page.locator("#toast").filter(has_text="Saved Inbox watch").wait_for(state="visible")
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)
    page.locator("#toast").filter(has_text="Done").wait_for(state="visible")
    page.locator("#scanCollapse").click()

    expect(page.locator("#btnMonitorJob")).to_be_enabled()
    page.locator("#btnMonitorJob").click()
    expect(page.locator("#btnMonitorJob")).to_have_text("Stop monitoring")
    expect(page.locator("#jobHint")).to_contain_text("Monitoring")

    shortcut = page.get_by_role("button", name="Monitoring 1 job")
    expect(shortcut).to_be_visible()
    expect(page.locator("#monitorJobsList")).to_contain_text("Last checked", timeout=15_000)
    page.locator("#cleanupJob").select_option("")
    page.locator("#paths").fill("/unsaved/cleanup")
    page.locator("#scanCollapse").click()
    expect(page.locator("#scanMain")).to_be_hidden()
    moved = duplicate_images.with_name("disconnected")
    duplicate_images.rename(moved)
    try:
        expect(shortcut).to_have_text("Monitoring 1 job · 1 issue", timeout=20_000)
        shortcut.click()
        expect(page.locator("#monitorHeading")).to_be_focused()
        expect(page.locator("#monitorJobsList")).to_contain_text("Waiting for missing folder")
        expect(page.locator("#monitorJobsList")).to_contain_text(str(duplicate_images))
    finally:
        moved.rename(duplicate_images)
    expect(shortcut).to_have_text("Monitoring 1 job", timeout=20_000)
    expect(page.locator("#cleanupJob")).to_have_value("")
    expect(page.locator("#paths")).to_have_value("/unsaved/cleanup")

    page.get_by_role("button", name="Stop monitoring Inbox watch").click()
    expect(page.locator("#btnMonitorStatus")).to_be_hidden()
    expect(page.locator("#monitoredJobs")).to_be_hidden()
    expect(page.locator("#paths")).to_have_value("/unsaved/cleanup")
    assert page_errors == []


@pytest.mark.e2e
def test_delete_all_exact_duplicates_auto_selects_and_trashes(
    page, live_dedupe_server: str, duplicate_images: Path
) -> None:
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.locator("#paths").fill(str(duplicate_images))
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)
    page.locator('.tab[data-kind="exact"]').click()
    page.locator(".group-item").first.click()
    page.locator("#members .card").first.wait_for(state="visible")
    # Let the scan's own "Done" toast clear so it cannot swallow the click.
    page.locator("#toast").wait_for(state="hidden", timeout=10_000)

    # Clear the suggested selection first (the exact copy list owns its own
    # per-copy Remove toggles): auto-delete must not depend on it.
    checked = page.locator("#members .sel-cb:checked")
    checked.first.wait_for(state="visible")
    assert checked.count() == 1
    checked.first.uncheck()
    expect(page.locator("#btnTrashExact")).to_be_disabled()
    expect(page.locator("#btnTrashAllExact")).to_be_enabled()

    # One click re-selects every non-keeper across all exact groups, previews,
    # and on confirm trashes them — exactly one copy of the pair survives.
    page.locator("#btnTrashAllExact").click()
    page.locator("#modalBackdrop").wait_for(state="visible")
    expect(page.locator("#modalConfirm")).to_have_text("Move to Trash")
    page.locator("#modalConfirm").click()
    page.locator("#toast").filter(has_text="Done").wait_for(state="visible")
    assert len(list(duplicate_images.iterdir())) == 1
    expect(page.locator('.tab[data-kind="exact"]')).to_contain_text("0")
    assert page_errors == []


@pytest.mark.e2e
def test_empty_results_offer_recovery_without_changing_selections(
    page, live_dedupe_server: str, duplicate_images: Path
) -> None:
    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.locator("#paths").fill(str(duplicate_images))
    page.locator("#btnScan").click()
    page.locator("#toast").filter(has_text="Done").wait_for(state="visible", timeout=20_000)
    exact_tab = page.locator('.tab[data-kind="exact"]')
    exact_tab.click()
    page.locator(".group-item").first.click()
    expect(page.locator("#members .sel-cb:checked")).to_have_count(1)
    expect(page.locator("#filteredCount")).to_have_text("1 of 1 groups shown")
    page.locator("#resultSort").select_option("date")

    page.locator("#resultSearch").fill("not-a-file")
    empty = page.locator(".group-empty")
    expect(empty).to_contain_text("No matching groups")
    expect(page.locator("#filteredCount")).to_have_text("0 of 1 groups shown")
    # Keyboard activation restores results and moves focus out of the removed button.
    empty.get_by_role("button", name="Clear filters").focus()
    page.keyboard.press("Enter")
    expect(page.locator("#resultSearch")).to_be_focused()
    expect(page.locator(".group-item")).to_have_count(1)
    expect(exact_tab).to_have_attribute("aria-selected", "true")
    expect(page.locator("#resultSort")).to_have_value("date")
    expect(page.locator("#members .sel-cb:checked")).to_have_count(1)

    page.locator("#filterMinWidth").fill("99999")
    expect(empty).to_contain_text("No matching groups")
    empty.get_by_role("button", name="Clear filters").click()
    expect(page.locator("#filterMinWidth")).to_have_value("")
    expect(page.locator(".group-item")).to_have_count(1)
    expect(page.locator("#members .sel-cb:checked")).to_have_count(1)

    # A genuinely empty category should not imply that clearing filters will help.
    page.locator('.tab[data-kind="faces"]').click()
    expect(empty).to_contain_text("No groups in this category")
    expect(empty.get_by_role("button", name="Clear filters")).to_have_count(0)
    empty.get_by_role("button", name="View all categories").click()
    all_tab = page.locator('.tab[data-kind="all"]')
    expect(all_tab).to_be_focused()
    expect(all_tab).to_have_attribute("aria-selected", "true")
    expect(page.locator(".group-item")).to_have_count(2)
    exact_tab.click()
    page.locator(".group-item").first.click()
    expect(page.locator("#members .sel-cb:checked")).to_have_count(1)


@pytest.mark.e2e
def test_lingering_hover_shows_a_full_image_preview(
    page, live_dedupe_server: str, duplicate_images: Path
) -> None:
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.locator("#paths").fill(str(duplicate_images))
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)
    page.locator('.tab[data-kind="all_files"]').click()
    page.locator(".group-item").first.click()
    thumb = page.locator("#members .thumb-wrap").first
    thumb.wait_for(state="visible")

    # A passing hover under two seconds never opens the quick-look.
    thumb.hover()
    page.wait_for_timeout(1_200)
    assert page.locator("#hoverPreview").is_hidden()

    # ...but lingering past two seconds shows the full-image preview, which then
    # swaps the cached thumbnail for the large preview variant.
    expect(page.locator("#hoverPreview")).to_be_visible(timeout=3_500)
    expect(page.locator("#hoverPreviewImage")).to_have_attribute(
        "src", re.compile(r"variant=preview")
    )

    # Moving off the thumbnail dismisses it.
    page.locator("#detailTitle").hover()
    expect(page.locator("#hoverPreview")).to_be_hidden()

    # Escape dismisses it too — and dismissal sticks until the pointer leaves
    # and re-enters the thumbnail.
    thumb.hover()
    expect(page.locator("#hoverPreview")).to_be_visible(timeout=3_500)
    page.keyboard.press("Escape")
    expect(page.locator("#hoverPreview")).to_be_hidden()

    # Clicking through the quick-look still acts on the card — on a Files
    # card that is now the one-click Trash, not the lightbox.
    page.locator("#detailTitle").hover()
    thumb.hover()
    expect(page.locator("#hoverPreview")).to_be_visible(timeout=3_500)
    thumb.click()
    expect(page.locator("#hoverPreview")).to_be_hidden()
    page.locator("#toast").filter(has_text="Moved").wait_for(state="visible")
    page.locator("#toastAction").click()
    page.locator("#toast").filter(has_text="restored").wait_for(state="visible")

    assert page_errors == []


@pytest.mark.e2e
def test_low_resolution_review_uses_left_delete_and_right_keep(
    page, live_dedupe_server: str, duplicate_images: Path
) -> None:
    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.locator("#optLowResolution").check(force=True)
    page.locator("#paths").fill(str(duplicate_images))
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)

    page.locator('.tab[data-kind="low_resolution"]').click()
    expect(page.locator(".group-item")).to_have_count(1)
    page.locator(".group-item").click()
    page.locator("#members .decision-card").wait_for(state="visible")
    assert page.locator("#members .decision-card").count() == 1

    page.keyboard.press("ArrowLeft")
    expect(page.locator("#detailMeta")).to_contain_text("1 reviewed")
    assert "1 marked Delete" in page.locator("#detailMeta").inner_text()

    page.keyboard.press("ArrowRight")
    expect(page.locator("#detailMeta")).to_contain_text("2 reviewed")
    assert "1 marked Delete" in page.locator("#detailMeta").inner_text()
    assert "0 remaining" in page.locator("#detailMeta").inner_text()

    # ↑ steps back to the previous candidate without changing any decision,
    # and ↓ steps forward again.
    page.keyboard.press("ArrowUp")
    expect(page.locator("#memberPagination .member-page-summary")).to_have_text("1 of 2")
    expect(page.locator("#detailMeta")).to_contain_text("2 reviewed")
    page.keyboard.press("ArrowDown")
    expect(page.locator("#memberPagination .member-page-summary")).to_have_text("2 of 2")

    # Revisit and correct the first decision without clearing the whole review.
    page.locator("#memberPagination .member-prev").click()
    page.keyboard.press("ArrowRight")
    expect(page.locator("#detailMeta")).to_contain_text("0 marked Delete")
    assert "2 reviewed" in page.locator("#detailMeta").inner_text()

    # A Low-res decision does not become eligible for the duplicate actions,
    # but it does enable the Low-res + Random review action.
    page.keyboard.press("ArrowLeft")
    expect(page.locator("#detailMeta")).to_contain_text("1 marked Delete")
    expect(page.locator("#btnTrashExact")).to_be_disabled()
    expect(page.locator("#btnTrashSimilar")).to_be_disabled()
    expect(page.locator("#btnTrashReview")).to_be_enabled()

    # The review action previews the quarantine split without moving anything.
    page.locator("#btnTrashReview").click()
    page.locator("#modalBackdrop").wait_for(state="visible")
    expect(page.locator("#modalTitle")).to_have_text(
        "Delete all selected Low-res + Random review files?"
    )
    expect(page.locator("#modalBody")).to_contain_text("_Dedupe Quarantine")
    expect(page.locator("#modalConfirm")).to_have_text("Move to Quarantine")
    page.locator("#modalCancel").click()
    page.locator("#modalBackdrop").wait_for(state="hidden")
    assert sorted(path.name for path in duplicate_images.iterdir()) == [
        "duplicate.png",
        "keeper.png",
    ]


@pytest.mark.e2e
def test_executed_trash_can_be_undone_from_the_result_toast(
    page, live_dedupe_server: str, duplicate_images: Path
) -> None:
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.locator("#paths").fill(str(duplicate_images))
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)
    page.locator(".group-item").first.click()
    page.locator("#members .card").first.wait_for(state="visible")
    # Let the scan's own "Done" toast clear so it cannot swallow the click.
    page.locator("#toast").wait_for(state="hidden", timeout=10_000)

    # Execute the exact-match Trash for real; the fixture lands in the Trash.
    page.locator("#btnTrashExact").click()
    page.locator("#modalBackdrop").wait_for(state="visible")
    expect(page.locator("#modalConfirm")).to_have_text("Move to Trash")
    page.locator("#modalConfirm").click()
    page.locator("#toast").filter(has_text="Done").wait_for(state="visible")
    # The keeper ranking decides which name survives; exactly one file goes.
    assert len(list(duplicate_images.iterdir())) == 1

    # The result toast carries a sticky Undo; pressing it opens the restore
    # sheet, which previews and then moves the file back to its original path.
    expect(page.locator("#toastAction")).to_be_visible()
    page.locator("#toastAction").click()
    page.locator("#modalBackdrop").wait_for(state="visible")
    expect(page.locator("#modalTitle")).to_have_text("Restore 1 file?")
    expect(page.locator("#modalBody")).to_contain_text("next scan")
    page.locator("#modalConfirm").click()
    page.locator("#toast").filter(has_text="Restored 1 file").wait_for(state="visible")
    assert sorted(path.name for path in duplicate_images.iterdir()) == [
        "duplicate.png",
        "keeper.png",
    ]

    # The review is not re-populated by the restore: the dissolved exact group
    # stays gone until a rescan.
    expect(page.locator('.tab[data-kind="exact"]')).to_contain_text("0")
    assert page_errors == []


@pytest.mark.e2e
def test_bulk_selection_and_advanced_filters(
    page, live_dedupe_server: str, duplicate_images: Path
) -> None:
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.locator("#paths").fill(str(duplicate_images))
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)
    page.locator(".group-item").first.click()
    page.locator("#members .card").first.wait_for(state="visible")

    # A path glob narrows the sidebar and Clear filters resets every result-display filter.
    # (Text filters are debounced; to_have_count auto-retries until they apply.)
    page.locator("#filterPathPattern").fill("*/no-such-folder/*")
    expect(page.locator(".group-item")).to_have_count(0)
    page.locator("#filterPathPattern").fill("*keeper*")
    # Quick cleanup returns Exact plus the All-Files browse group.
    expect(page.locator(".group-item")).to_have_count(2)
    page.locator("#resultSearch").fill("keeper")
    page.locator("#issuesOnly").check()
    page.locator("#btnClearFilters").click()
    expect(page.locator(".group-item")).to_have_count(2)
    assert page.locator("#resultSearch").input_value() == ""
    assert not page.locator("#issuesOnly").is_checked()

    page.locator('.tab[data-kind="exact"]').click()
    expect(page.locator(".group-item")).to_have_count(1)

    # Bulk operations always leave one member of a duplicate group behind.
    page.locator("#btnBulkNone").click()
    page.locator("#toast").filter(has_text="Select none").wait_for()
    page.locator("#members .sel-cb").first.wait_for(state="visible")
    assert page.locator("#members .sel-cb:checked").count() == 0
    page.locator("#btnBulkAll").click()
    page.locator("#toast").filter(has_text="Select all").wait_for()
    expect(page.locator("#members .sel-cb:checked")).to_have_count(1)
    assert page.locator("#members .card.keep").count() == 1

    # The review sheet states how long its server-issued preview stays valid.
    page.locator("#btnTrashExact").click()
    page.locator("#modalBackdrop").wait_for(state="visible")
    assert "preview valid for" in page.locator("#modalValidity").inner_text()
    page.locator("#modalCancel").click()
    page.locator("#modalBackdrop").wait_for(state="hidden")
    assert sorted(path.name for path in duplicate_images.iterdir()) == [
        "duplicate.png",
        "keeper.png",
    ]
    assert page_errors == []


@pytest.mark.e2e
def test_similar_cards_show_percentage_and_use_a_separate_bulk_scope(
    page, tmp_path: Path
) -> None:
    media = tmp_path / "media"
    media.mkdir()
    records = []
    for name, phash in (
        ("keeper.png", "0000000000000000"),
        ("similar.png", "0000000000000001"),
    ):
        path = media / name
        Image.new("RGB", (48, 32), (25, 100, 180)).save(path)
        stat = path.stat()
        records.append(FileRecord(
            path=str(path),
            size=stat.st_size,
            mtime=stat.st_mtime,
            media_type=MediaType.IMAGE,
            extension=".png",
            width=48,
            height=32,
            phash=phash,
            dhash="0000000000000000",
            tile_phashes="t2:" + ",".join(["0000000000000000"] * 5),
        ))
    groups = build_groups([], [records])
    groups[0].suggested_keep = records[0].path
    app = create_app(
        ScanResult(roots=[str(media)], files=records, groups=groups),
        review_session_path=tmp_path / "review.json",
    )

    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        page.locator("#results").wait_for(state="visible", timeout=10_000)

        expect(page.locator("#btnTrashExact")).to_have_text("No exact copies selected")
        # The footer names what each batch action would move.
        expect(page.locator("#btnTrashSimilar")).to_have_text(
            re.compile(r"^Delete 1 similar match · ")
        )
        expect(page.locator("#btnTrashReview")).to_have_text(
            "No low-res or random files staged"
        )
        expect(page.locator("#btnTrashReview")).to_be_disabled()
        # Each tab offers only its own batch action; the one-click reviews
        # (Files here) have none, so the footer steps aside.
        page.locator('.tab[data-kind="low_resolution"]').click()
        expect(page.locator("#btnTrashSimilar")).to_be_hidden()
        expect(page.locator("#btnTrashReview")).to_be_visible()
        page.locator('.tab[data-kind="all_files"]').click()
        expect(page.locator("#actionBar")).to_be_hidden()
        page.locator('.tab[data-kind="similar"]').click()
        expect(page.locator("#actionBar")).to_be_visible()
        expect(page.locator("#btnTrashReview")).to_be_hidden()
        # Let the tab filter settle; the default All view also lists the
        # All-Files browse group, so an unsettled list has more than one row.
        expect(page.locator(".group-item")).to_have_count(1)
        page.locator(".group-item").click()
        # Similar groups open as a side-by-side pair: the suggested keeper
        # anchors the reference panel and the other member is under review.
        expect(page.locator("#members .swipe-keeper")).to_be_visible()
        expect(page.locator("#members .swipe-card.swipe-top")).to_be_visible()
        expect(page.locator("#members .swipe-sim")).to_contain_text("99.8% match")
        # The classic list view stays available behind the view toggle.
        page.locator("#btnSimilarView").click()
        expect(page.locator("#members .evidence")).to_contain_text([
            "100% Similar",
            "99.8% Similar",
        ])
        expect(page.locator("#members .evidence").last).to_contain_text("not a probability")
        page.locator("#btnTrashSimilar").click()
        expect(page.locator("#modalTitle")).to_have_text(
            "Delete all selected similar matches?"
        )
        page.locator("#modalCancel").click()


@pytest.mark.e2e
def test_similar_swipe_deck_decides_pairs_with_undo(page, tmp_path: Path) -> None:
    """→ keeps both copies and never re-pairs them; ← calls it the same photo
    and moves the copy to Trash; ⌫ undoes the last decision."""
    media = tmp_path / "media"
    media.mkdir()
    records = []
    for name, phash in (
        ("keeper.png", "0000000000000000"),
        ("first.png", "0000000000000001"),
        ("second.png", "0000000000000002"),
    ):
        path = media / name
        Image.new("RGB", (48, 32), (25, 100, 180)).save(path)
        stat = path.stat()
        records.append(FileRecord(
            path=str(path),
            size=stat.st_size,
            mtime=stat.st_mtime,
            media_type=MediaType.IMAGE,
            extension=".png",
            width=48,
            height=32,
            phash=phash,
            dhash="0000000000000000",
            tile_phashes="t2:" + ",".join(["0000000000000000"] * 5),
        ))
    groups = build_groups([], [records])
    groups[0].suggested_keep = records[0].path
    app = create_app(
        ScanResult(roots=[str(media)], files=records, groups=groups),
        review_session_path=tmp_path / "review.json",
    )
    app.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hash-cache.sqlite3")

    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        page.locator("#results").wait_for(state="visible", timeout=10_000)
        page.locator('.tab[data-kind="similar"]').click()
        expect(page.locator(".group-item")).to_have_count(1)
        page.locator(".group-item").click()

        # The reference anchors the left panel; the copy under review sits on
        # the right as the draggable card.
        expect(page.locator("#members .swipe-keeper")).to_be_visible()
        expect(page.locator("#members .swipe-card")).to_have_count(1)
        expect(page.locator("#detailMeta")).to_contain_text("0 of 2 compared")

        # → marks the pair distinct: both files stay on disk and the next
        # pair cycles in.
        page.keyboard.press("ArrowRight")
        page.locator("#toast").filter(has_text="Different").wait_for(state="visible")
        expect(page.locator("#members .swipe-card")).to_have_count(1)
        assert (media / "first.png").exists()
        # The Undo toast is sticky — dismiss it so the next toast can show.
        page.locator("#toastDismiss").click()

        # ← calls it the same photo: the copy moves to Trash and the deck
        # reports completion.
        page.keyboard.press("ArrowLeft")
        page.locator("#toast").filter(has_text="Same photo").wait_for(state="visible")
        assert not (media / "second.png").exists()
        assert (media / "keeper.png").exists()
        expect(page.locator("#members .swipe-done")).to_be_visible()
        expect(page.locator("#detailMeta")).to_contain_text("1 in Trash")
        page.locator("#toastDismiss").click()

        # ⌫ undoes the Trash: the card returns to the deck and the file comes
        # back.
        page.keyboard.press("Backspace")
        page.locator("#toast").filter(has_text="restored").wait_for(state="visible")
        assert (media / "second.png").exists()
        expect(page.locator("#members .swipe-top")).to_be_visible()


def _similar_board_app(tmp_path: Path, group_count: int = 2):
    """Similar groups of three PNGs each (keeper + two copies)."""
    media = tmp_path / "media"
    media.mkdir()
    records_by_group = []
    files = []
    for group_index in range(group_count):
        records = []
        for name, phash in (("keeper", "0000000000000000"), ("copy-a", "0000000000000001"),
                            ("copy-b", "0000000000000002")):
            path = media / f"g{group_index}-{name}.png"
            Image.new("RGB", (48, 32), (25 + 40 * group_index, 100, 180)).save(path)
            stat = path.stat()
            records.append(FileRecord(
                path=str(path),
                size=stat.st_size,
                mtime=stat.st_mtime,
                media_type=MediaType.IMAGE,
                extension=".png",
                width=48,
                height=32,
                device=stat.st_dev,
                inode=stat.st_ino,
                mtime_ns=stat.st_mtime_ns,
                phash=phash,
                dhash="0000000000000000",
                tile_phashes="t2:" + ",".join(["0000000000000000"] * 5),
            ))
        records_by_group.append(records)
        files.extend(records)
    groups = build_groups([], records_by_group)
    for group, records in zip(groups, records_by_group, strict=True):
        group.suggested_keep = records[0].path
        group.selected_for_removal = [record.path for record in records[1:]]
    app = create_app(
        ScanResult(roots=[str(media)], files=files, groups=groups),
        review_session_path=tmp_path / "review.json",
    )
    app.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hash-cache.sqlite3")
    return app, media


@pytest.mark.e2e
@pytest.mark.similar_board
def test_similar_board_reviews_every_group_and_trashes_in_one_batch(page, tmp_path: Path) -> None:
    """The board shows every Similar group at once; clicks and keys change
    selections only, and one confirmed batch moves every marked copy."""
    app, media = _similar_board_app(tmp_path)
    page.set_viewport_size({"width": 1400, "height": 900})

    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        page.locator("#results").wait_for(state="visible", timeout=10_000)
        page.locator('.tab[data-kind="similar"]').click()

        # The board replaces the sidebar and the single-group pane.
        expect(page.locator("#similarBoard")).to_be_visible()
        expect(page.locator(".sidebar")).to_be_hidden()
        expect(page.locator(".board-row")).to_have_count(2)
        expect(page.locator(".board-row").first.locator(".board-tile")).to_have_count(3)
        expect(page.locator("#btnTrashSimilar")).to_have_text(re.compile(r"^Move 4 copies to Trash"))
        expect(page.locator("#btnTrashReview")).to_be_hidden()

        # Clicking a copy keeps it; nothing moves on disk.
        first_row = page.locator(".board-row").first
        first_row.locator(".board-tile").nth(1).locator(".board-thumb").click()
        expect(first_row.locator(".board-tile").nth(1)).to_have_class(re.compile(r"\bkeep\b"))
        expect(page.locator("#btnTrashSimilar")).to_have_text(re.compile(r"^Move 3 copies to Trash"))
        assert (media / "g0-copy-a.png").exists()

        # Shift+K keeps only the focused copy: the old keeper is now marked.
        page.keyboard.press("Shift+K")
        expect(first_row.locator(".board-tile").nth(0)).to_have_class(re.compile(r"\bremove\b"))
        expect(first_row.locator(".board-tile").nth(1)).to_have_class(re.compile(r"\bkeep\b"))
        expect(first_row.locator(".board-tile").nth(2)).to_have_class(re.compile(r"\bremove\b"))

        # The last kept file of a group cannot be marked.
        page.keyboard.press("Space")
        page.locator("#toast").filter(has_text="keeps at least one file").wait_for(state="visible")
        expect(first_row.locator(".board-tile").nth(1)).to_have_class(re.compile(r"\bkeep\b"))

        # j moves to the next row; n marks it not duplicates and leaves an
        # Undo in place.
        page.keyboard.press("j")
        expect(page.locator(".board-row").nth(1)).to_have_class(re.compile(r"\bfocused\b"))
        page.keyboard.press("n")
        expect(page.locator(".board-row.dismissed")).to_have_count(1)
        expect(page.locator("#countSimilar")).to_have_text("1")
        expect(page.locator("#btnTrashSimilar")).to_have_text(re.compile(r"^Move 2 copies to Trash"))
        page.locator(".board-undo-distinct").click()
        expect(page.locator(".board-row.dismissed")).to_have_count(0)
        expect(page.locator(".board-row")).to_have_count(2)
        expect(page.locator("#btnTrashSimilar")).to_have_text(re.compile(r"^Move 4 copies to Trash"))

        # One confirmed batch moves every marked copy, and one Undo restores it.
        page.keyboard.press("A")
        expect(page.locator("#modalTitle")).to_have_text("Delete all selected similar matches?")
        page.locator("#modalConfirm").click()
        page.locator("#toast").filter(has_text="Done: 4 ok").wait_for(state="visible")
        assert sorted(path.name for path in media.iterdir()) == ["g0-copy-a.png", "g1-keeper.png"]
        expect(page.locator(".board-empty")).to_be_visible()
        page.locator("#toastAction").click()
        expect(page.locator("#modalTitle")).to_have_text("Restore 4 files?")
        page.locator("#modalConfirm").click()
        page.locator("#toast").filter(has_text="Restored 4 files").wait_for(state="visible")
        assert len(list(media.iterdir())) == 6


@pytest.mark.e2e
@pytest.mark.similar_board
def test_similar_board_hands_off_to_compare_and_back(page, tmp_path: Path) -> None:
    app, _media = _similar_board_app(tmp_path)

    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        page.locator("#results").wait_for(state="visible", timeout=10_000)
        page.locator('.tab[data-kind="similar"]').click()
        expect(page.locator(".board-row")).to_have_count(2)

        # Enter opens the focused row in the lightbox; its remove toggle
        # repaints the row underneath.
        page.locator(".board-row").first.locator(".board-thumb").first.focus()
        page.keyboard.press("ArrowRight")
        page.keyboard.press("Enter")
        expect(page.locator("#lightbox")).to_be_visible()
        expect(page.locator("#lbCounter")).to_have_text("2 / 3")
        page.locator("#lbSelect").click()
        expect(page.locator("#lbSelect")).to_have_text("Mark for removal")
        page.keyboard.press("Escape")
        expect(
            page.locator(".board-row").first.locator(".board-tile").nth(1)
        ).to_have_class(re.compile(r"\bkeep\b"))

        # Compare opens the swipe deck for the row; Board comes back to it.
        page.locator(".board-row").nth(1).locator(".board-compare").click()
        expect(page.locator("#similarBoard")).to_be_hidden()
        expect(page.locator("#members .swipe-review")).to_be_visible()
        page.locator("#btnSimilarBoard").click()
        expect(page.locator("#similarBoard")).to_be_visible()
        expect(page.locator(".board-row").nth(1)).to_have_class(re.compile(r"\bfocused\b"))

        # The choice persists across reloads.
        page.reload(wait_until="domcontentloaded")
        page.locator("#results").wait_for(state="visible", timeout=10_000)
        page.locator('.tab[data-kind="similar"]').click()
        expect(page.locator("#similarBoard")).to_be_visible()


@pytest.mark.e2e
@pytest.mark.similar_board
def test_list_view_mark_distinct_is_one_click_and_undoable(page, tmp_path: Path) -> None:
    app, _media = _similar_board_app(tmp_path)
    page.add_init_script("localStorage.setItem('dedupe.similarView', 'grid');")

    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        page.locator("#results").wait_for(state="visible", timeout=10_000)
        page.locator('.tab[data-kind="similar"]').click()
        expect(page.locator(".group-item")).to_have_count(2)
        page.locator(".group-item").first.click()

        # One click marks the group — no confirmation sheet.
        page.locator("#btnMarkDistinct").click()
        expect(page.locator(".group-item")).to_have_count(1)
        expect(page.locator("#modalBackdrop")).to_be_hidden()

        # The toast's Undo puts the group back in review.
        expect(page.locator("#toastAction")).to_be_visible()
        page.locator("#toastAction").click()
        expect(page.locator(".group-item")).to_have_count(2)
        expect(page.locator("#toast")).to_contain_text("Back in review")


@contextmanager
def _serve_app(app):
    server = make_server("127.0.0.1", 0, app, threaded=True)
    server.daemon_threads = True
    server.block_on_close = False
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}"
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            assert response.status == 200
        yield url
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
        assert not thread.is_alive()


@pytest.mark.e2e
def test_mac_review_moves_to_trash_in_one_click_and_restores_files(
    page, tmp_path: Path, duplicate_images: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEDUPE_NATIVE_SHELL", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    trash = tmp_path / "trash"
    trash.mkdir()

    def move_to_test_trash(source, batch=None):
        destination = trash / source.name
        return source.rename(destination)

    monkeypatch.setattr(actions_module, "_send_to_trash", move_to_test_trash)
    app = create_app(review_session_path=tmp_path / "review.json")
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": 900, "height": 592})

    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        shell = page.locator("body.mac-app")
        expect(shell).to_have_attribute("data-mac-view", "setup")
        expect(page.get_by_role("heading", name="Set up a media scan")).to_be_visible()
        page.get_by_role("button", name="Scan Options").click()
        page.locator("#paths").fill(str(duplicate_images))
        page.locator("#btnScan").click()

        expect(shell).to_have_attribute("data-mac-view", "review", timeout=20_000)
        exact = page.locator('.tab[data-kind="exact"]')
        expect(exact).to_have_attribute("aria-selected", "true")
        expect(page.locator("#members .card")).to_have_count(2)
        expect(page.locator("#macReviewSource")).to_have_text(duplicate_images.name)

        page.locator("#members .thumb-wrap").first.click()
        expect(page.locator("#lightbox")).to_be_visible()
        page.locator("#lbClose").click()

        page.locator("#macMoreTools").click()
        page.locator("#macHistory").click()
        expect(page.locator("#historyTitle")).to_be_visible()
        page.locator("#btnCloseHistory").click()
        page.locator("#macMoreTools").click()
        page.locator("#macShortcuts").click()
        expect(page.locator("#helpTitle")).to_be_visible()
        page.locator("#helpClose").click()

        page.locator("#macMoreTools").click()
        page.get_by_role("button", name="All Files", exact=True).click()
        expect(page.locator('.tab[data-kind="all_files"]')).to_have_attribute("aria-selected", "true")
        exact.click()
        page.get_by_role("button", name="Move 1 to Trash", exact=True).click()
        expect(page.locator("#macActionResultTitle")).to_have_text("1 file moved to Trash")
        expect(page.locator("#modalBackdrop")).to_be_hidden()
        expect(shell).to_have_attribute("data-mac-view", "review")
        expect(page.locator("#results")).to_be_visible()
        assert len(list(duplicate_images.iterdir())) == 1
        assert len(list(trash.iterdir())) == 1

        page.locator("#macActionUndo").click()
        expect(page.locator("#modalTitle")).to_have_text("Restore 1 file?")
        page.locator("#modalConfirm").click()
        expect(page.locator("#toast")).to_contain_text("Restored 1 file")
        assert len(list(duplicate_images.iterdir())) == 2
        assert list(trash.iterdir()) == []
        expect(shell).to_have_attribute("data-mac-view", "review")
        page.locator("#macNewScan").click()
        expect(shell).to_have_attribute("data-mac-view", "setup")
        page.set_viewport_size({"width": 390, "height": 592})
        expect(page.locator("#btnScan")).to_be_in_viewport()
        page.locator("#btnCollapseScan").click()
        expect(shell).to_have_attribute("data-mac-view", "review")
        assert errors == []


@pytest.mark.e2e
@pytest.mark.parametrize("changed", [False, True], ids=["combined", "changed-file"])
def test_mac_trash_uses_marked_files_across_exact_and_similar(
    page, tmp_path: Path, duplicate_images: Path, monkeypatch: pytest.MonkeyPatch, changed: bool
) -> None:
    monkeypatch.setenv("DEDUPE_NATIVE_SHELL", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setattr(actions_module, "_send_to_trash", lambda source, batch: source.rename(
        trash / source.name
    ))
    for name, color in (("similar-keep.png", "green"), ("similar-marked.png", "blue")):
        Image.new("RGB", (48, 32), color).save(duplicate_images / name)
    records = []
    for name in ("keeper.png", "duplicate.png", "similar-keep.png", "similar-marked.png"):
        path = duplicate_images / name
        stat = path.stat()
        records.append(FileRecord(
            path=str(path), size=stat.st_size, mtime=stat.st_mtime, media_type=MediaType.IMAGE,
            extension=".png", device=stat.st_dev, inode=stat.st_ino, mtime_ns=stat.st_mtime_ns,
        ))
    groups = build_groups([records[:2]], [records[2:]])
    for group, keeper, marked in zip(groups, records[::2], records[1::2], strict=True):
        group.suggested_keep = keeper.path
        group.selected_for_removal = [marked.path]
    app = create_app(
        ScanResult(roots=[str(duplicate_images)], files=records, groups=groups),
        review_session_path=tmp_path / "review.json",
    )
    page.set_viewport_size({"width": 1120, "height": 720})
    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        button = page.get_by_role("button", name="Move 2 to Trash", exact=True)
        expect(button).to_be_visible()
        expect(page.locator("#macMarkedSize")).to_contain_text("1 exact + 1 similar")
        page.locator('.tab[data-kind="similar"]').click()
        expect(button).to_be_enabled()
        if changed:
            Path(records[1].path).write_bytes(b"changed since the scan")
        button.click()
        if changed:
            expect(page.locator("#modalTitle")).to_have_text("Review 1 unavailable file")
            expect(page.locator("#modalBody")).to_contain_text("duplicate.png")
            expect(page.locator("#modalBody")).to_contain_text("1 verified file")
            assert not list(trash.iterdir())
            page.get_by_role("button", name="Move 1 to Trash", exact=True).click()

        count = 1 if changed else 2
        expect(page.locator("#macActionResultTitle")).to_have_text(
            f"{count} {'file' if changed else 'files'} moved to Trash"
        )
        expect(page.locator("#modalBackdrop")).to_be_hidden()
        expect(page.locator('.tab[data-kind="similar"]')).to_have_attribute("aria-selected", "true")
        expect(page.locator("#macActionUndo")).to_be_enabled()
        result_title = page.locator("#macActionResultTitle").bounding_box()
        result_size = page.locator("#macActionResultSize").bounding_box()
        assert result_title and result_size and abs(result_title["y"] - result_size["y"]) < 4
        assert {path.name for path in trash.iterdir()} == (
            {"similar-marked.png"} if changed else {"duplicate.png", "similar-marked.png"}
        )
        assert all(Path(records[i].path).exists() for i in (0, 2))
        assert Path(records[1].path).exists() == changed


@pytest.mark.e2e
def test_mac_scan_options_fit_with_long_recent_paths(
    page, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEDUPE_NATIVE_SHELL", "1")
    long_path = "/Users/test/Library/Mobile Documents/" + "Long archive folder/" * 12 + "Photos"
    page.add_init_script(
        f"localStorage.setItem('dedupe.recentPaths', {json.dumps(json.dumps([long_path]))})"
    )
    page.emulate_media(color_scheme="dark")
    page.set_viewport_size({"width": 390, "height": 600})
    app = create_app(review_session_path=tmp_path / "review.json")

    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        toggle = page.get_by_role("button", name="Scan Options")
        options = page.locator("#macScanOptions")
        panel = page.locator("#scanPanel")
        expect(options).to_be_hidden()
        expect(page.get_by_label("Scan goal")).to_be_visible()
        toggle.press("Enter")
        expect(toggle).to_have_attribute("aria-expanded", "true")
        expect(options).to_be_visible()
        expect(page.get_by_label("Scan goal")).to_have_css("appearance", "none")
        expect(page.locator("#cleanupJob")).to_have_css("height", "36px")

        recent = page.locator("#recentPaths .recent-chip")
        expect(recent).to_have_attribute("title", long_path)
        expect(recent.locator(".mac-path-name")).to_have_text("Photos")
        recent.click()
        expect(page.locator("#paths")).to_have_value(long_path)
        expect(page.locator("#pathChips")).to_contain_text("Photos")

        for width in (390, 640, 900):
            page.set_viewport_size({"width": width, "height": 600})
            assert panel.evaluate("(panel) => panel.scrollWidth === panel.clientWidth")
            assert options.evaluate("(options) => options.scrollWidth === options.clientWidth")
        panel.evaluate("(panel) => panel.scrollTop = panel.scrollHeight")
        expect(page.locator("#btnScan")).to_be_in_viewport()
        toggle.click()
        expect(toggle).to_have_attribute("aria-expanded", "false")
        expect(options).to_be_hidden()


@pytest.mark.e2e
def test_non_human_delete_is_one_click_and_undoable(page, tmp_path: Path) -> None:
    media = tmp_path / "media"
    media.mkdir()
    records = []
    # Mixed orientations: previews must still render at one uniform size.
    for index, (color, size) in enumerate(
        (((36, 128, 72), (72, 48)), ((110, 92, 28), (48, 72)))
    ):
        path = media / f"mixed-{index}.png"
        Image.new("RGB", size, color).save(path)
        stat = path.stat()
        records.append(
            FileRecord(
                path=str(path),
                size=stat.st_size,
                mtime=stat.st_mtime,
                media_type=MediaType.IMAGE,
                extension=".png",
                device=stat.st_dev,
                inode=stat.st_ino,
                mtime_ns=stat.st_mtime_ns,
                human_detection_status="no_person_detected",
                human_detection_signature=human_detection_signature(),
            )
        )
    result = ScanResult(
        roots=[str(media)],
        files=records,
        groups=build_no_human_groups(records),
    )
    newest = Path(max(records, key=lambda record: record.mtime_ns).path)
    app = create_app(result, review_session_path=tmp_path / "review.json")
    app.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hash-cache.sqlite3")

    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        page.locator("#results").wait_for(state="visible", timeout=10_000)
        page.locator(".group-item").first.click()
        page.locator("#members .triage-card").first.wait_for(state="visible")
        assert page.locator("#members .card").count() == 2
        assert page.locator("#modalBackdrop").is_hidden()

        # Results auto-select the first group, then the click fetches it again.
        # Each selectGroup replaces the member DOM. Playwright bounding_box()
        # returns None on a detached node, so measure sizes in this wait —
        # a mid-wait re-render just retries instead of failing the assertion.
        page.wait_for_function(
            """() => {
              const wraps = [...document.querySelectorAll("#members .triage-card .thumb-wrap")];
              if (wraps.length !== 2) return false;
              const boxes = wraps.map((el) => el.getBoundingClientRect());
              return (
                boxes.every((box) => box.width > 0 && box.height > 0)
                && boxes[0].width === boxes[1].width
                && boxes[0].height === boxes[1].height
              );
            }"""
        )

        # Clicking the picture itself is the one-click Trash.
        page.locator("#members .thumb-wrap").first.click()
        expect(page.locator("#modalBackdrop")).to_be_hidden()
        page.locator("#toast").filter(has_text="Moved").wait_for()
        expect(page.locator("#toastAction")).to_be_visible()
        # The trashed card stays in place as a placeholder so the grid never reflows.
        expect(page.locator("#members .card")).to_have_count(2)
        expect(page.locator("#members .card.deleted")).to_have_count(1)
        expect(page.locator("#members .deleted-preview")).to_contain_text("Moved to Trash")
        assert not newest.exists()

        page.locator("#toastAction").click()
        page.locator("#toast").filter(has_text="restored").wait_for()
        expect(page.locator("#members .card")).to_have_count(2)
        expect(page.locator("#members .card.deleted")).to_have_count(0)
        assert newest.exists()

        page.locator("#members .card .name").nth(1).click()
        page.keyboard.press("d")
        expect(page.locator("#modalBackdrop")).to_be_hidden()
        page.locator("#toast").filter(has_text="Moved").wait_for()
        expect(page.locator("#members .card")).to_have_count(2)
        expect(page.locator("#members .card.deleted")).to_have_count(1)


@pytest.mark.e2e
def test_all_files_review_trashes_uncategorized_files_from_the_lightbox(
    page, tmp_path: Path
) -> None:
    """The Files tab sifts a whole folder: arrows step, d trashes, undo restores."""
    media = tmp_path / "media"
    media.mkdir()
    records = []
    for index, color in enumerate(((36, 128, 72), (110, 92, 28), (180, 60, 60))):
        path = media / f"plain-{index}.png"
        Image.new("RGB", (48, 32), color).save(path)
        stat = path.stat()
        records.append(
            FileRecord(
                path=str(path),
                size=stat.st_size,
                mtime=stat.st_mtime,
                media_type=MediaType.IMAGE,
                extension=".png",
                device=stat.st_dev,
                inode=stat.st_ino,
                mtime_ns=stat.st_mtime_ns,
            )
        )
    # No detector category matched: the result carries no review groups at all,
    # and the app still synthesizes the per-folder All-Files browse group.
    result = ScanResult(roots=[str(media)], files=records, groups=[])
    app = create_app(result, review_session_path=tmp_path / "review.json")
    app.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hash-cache.sqlite3")

    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        page.locator("#results").wait_for(state="visible", timeout=10_000)
        page.get_by_role("tab", name="Files 3").click()
        page.locator(".group-item").first.click()
        page.locator("#members .triage-card").first.wait_for(state="visible")
        assert page.locator("#members .card").count() == 3
        # The sidebar row names the scanned folder; the detail title does too.
        expect(page.locator(".badge.all_files")).to_have_text("all files")
        expect(page.locator(".group-item")).to_contain_text("media")
        expect(page.locator("#detailTitle")).to_contain_text("All files")
        expect(page.locator("#detailTitle")).to_contain_text("media")

        # Cards are triage-style: clicking a picture trashes it, the former
        # Trash button now enlarges it, and there are no selection checkboxes.
        expect(page.locator("#members .card-actions .enlarge-candidate")).to_have_count(3)
        expect(page.locator("#members .sel-cb")).to_have_count(0)

        page.locator("#members .card-actions .enlarge-candidate").first.click()
        page.locator("#lightbox").wait_for(state="visible")
        expect(page.locator("#lbCounter")).to_have_text("1 / 3")
        expect(page.locator("#lbDelete")).to_be_visible()

        page.keyboard.press("ArrowRight")
        expect(page.locator("#lbCounter")).to_have_text("2 / 3")
        victim = Path(page.locator("#lbMeta").inner_text())

        page.keyboard.press("d")
        expect(page.locator("#modalBackdrop")).to_be_hidden()
        page.locator("#toast").filter(has_text="Moved").wait_for()
        assert not victim.exists()
        # The lightbox auto-advances to the next file and keeps going.
        expect(page.locator("#lightbox")).to_be_visible()
        expect(page.locator("#lbCounter")).to_have_text("2 / 2")
        page.keyboard.press("Escape")
        page.locator("#lightbox").wait_for(state="hidden")
        expect(page.locator("#members .card.deleted")).to_have_count(1)

        page.locator("#toastAction").click()
        page.locator("#toast").filter(has_text="restored").wait_for()
        assert victim.exists()
        expect(page.locator("#members .card.deleted")).to_have_count(0)


@pytest.mark.e2e
def test_clicking_a_triage_picture_trashes_it_and_its_trash_button_enlarges(
    page, tmp_path: Path
) -> None:
    """In the All tab's triage grids the picture itself is the one-click
    Trash; the button that used to say Trash now opens the lightbox."""
    media = tmp_path / "media"
    media.mkdir()
    records = []
    for index, color in enumerate(((36, 128, 72), (110, 92, 28), (180, 60, 60))):
        path = media / f"plain-{index}.png"
        Image.new("RGB", (48, 32), color).save(path)
        stat = path.stat()
        records.append(
            FileRecord(
                path=str(path),
                size=stat.st_size,
                mtime=stat.st_mtime,
                media_type=MediaType.IMAGE,
                extension=".png",
                device=stat.st_dev,
                inode=stat.st_ino,
                mtime_ns=stat.st_mtime_ns,
            )
        )
    result = ScanResult(roots=[str(media)], files=records, groups=[])
    app = create_app(result, review_session_path=tmp_path / "review.json")
    app.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hash-cache.sqlite3")

    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        page.locator("#results").wait_for(state="visible", timeout=10_000)
        # The All tab is where a finished scan lands; stay on it.
        expect(page.locator(".tab.active")).to_have_attribute("data-kind", "all")
        page.locator(".group-item").first.click()
        page.locator("#members .triage-card").first.wait_for(state="visible")
        assert page.locator("#members .card").count() == 3

        # The picture trashes rather than enlarges, so hovering it shows the
        # custom SVG delete target cursor, not the zoom-in magnifying glass.
        thumb_cursor = page.evaluate(
            "getComputedStyle("
            "document.querySelector('#members .thumb-wrap[data-click-trash]')"
            ").cursor"
        )
        assert 'url("data:image/svg+xml,' in thumb_cursor
        assert thumb_cursor.endswith("pointer")

        # The former Trash button is now the way to enlarge a picture.
        expect(page.locator("#members .card-actions .enlarge-candidate")).to_have_count(3)
        expect(page.locator("#members .card-actions .enlarge-candidate").first).to_have_text(
            "Enlarge"
        )
        expect(page.locator("#members .card-actions .delete-candidate")).to_have_count(0)
        page.locator("#members .card-actions .enlarge-candidate").first.click()
        page.locator("#lightbox").wait_for(state="visible")
        expect(page.locator("#lbCounter")).to_have_text("1 / 3")
        page.keyboard.press("Escape")
        page.locator("#lightbox").wait_for(state="hidden")

        # Clicking the picture moves that file to Trash, undoably.
        victim = Path(page.locator("#members .card").first.get_attribute("data-path"))
        page.locator("#members .thumb-wrap").first.click()
        expect(page.locator("#modalBackdrop")).to_be_hidden()
        expect(page.locator("#lightbox")).to_be_hidden()
        page.locator("#toast").filter(has_text="Moved").wait_for()
        assert not victim.exists()
        expect(page.locator("#members .card.deleted")).to_have_count(1)

        page.locator("#toastAction").click()
        page.locator("#toast").filter(has_text="restored").wait_for()
        assert victim.exists()
        expect(page.locator("#members .card.deleted")).to_have_count(0)


@pytest.mark.e2e
@pytest.mark.parametrize("native_shell", [False, True], ids=["browser", "mac"])
def test_crop_zone_toggles_per_card_and_for_the_whole_review(
    page, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_shell: bool
) -> None:
    """A suggested crop zone can be hidden to see the untouched picture and
    shown again, one card at a time or for every card together."""
    from dedupe.borders import BORDER_SIGNATURE
    from dedupe.grouping import build_crop_groups

    if native_shell:
        monkeypatch.setenv("DEDUPE_NATIVE_SHELL", "1")
    media = tmp_path / "media"
    media.mkdir()
    records = []
    for index in range(2):
        path = media / f"framed-{index}.png"
        canvas = Image.new("RGB", (320, 240), (0, 0, 0))
        canvas.paste(Image.effect_noise((320, 180), 60).convert("RGB"), (0, 30))
        canvas.save(path)
        stat = path.stat()
        records.append(
            FileRecord(
                path=str(path),
                size=stat.st_size,
                mtime=stat.st_mtime,
                media_type=MediaType.IMAGE,
                extension=".png",
                device=stat.st_dev,
                inode=stat.st_ino,
                mtime_ns=stat.st_mtime_ns,
                width=320,
                height=240,
                border_crop="0,30,320,210,320,240",
                border_signature=BORDER_SIGNATURE,
            )
        )
    result = ScanResult(
        roots=[str(media)], files=records, groups=build_crop_groups(records)
    )
    app = create_app(result, review_session_path=tmp_path / "review.json")
    app.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hash-cache.sqlite3")

    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        page.locator("#results").wait_for(state="visible", timeout=10_000)
        if native_shell:
            page.locator("#macMoreTools").click()
            page.get_by_role("button", name="Crop Suggestions", exact=True).click()
        else:
            page.locator('.tab[data-kind="crop"]').click()
        page.locator(".group-item").first.click()
        cards = page.locator("#members .crop-card")
        expect(cards).to_have_count(2)
        expect(cards.nth(0).locator(".crop-box")).to_be_visible()
        expect(cards.nth(1).locator(".crop-box")).to_be_visible()

        # Per-card: hide one zone; its neighbour keeps showing what goes.
        toggle = cards.nth(0).locator(".crop-zone-toggle")
        expect(toggle).to_have_text("Hide zone")
        expect(toggle).to_have_attribute("aria-pressed", "true")
        toggle.click()
        expect(cards.nth(0).locator(".crop-box")).to_be_hidden()
        expect(cards.nth(1).locator(".crop-box")).to_be_visible()
        expect(toggle).to_have_text("Show zone")
        expect(toggle).to_have_attribute("aria-pressed", "false")
        toggle.click()
        expect(cards.nth(0).locator(".crop-box")).to_be_visible()

        # Keyboard: v toggles the focused card's zone.
        cards.nth(1).locator(".name").click()
        page.keyboard.press("v")
        expect(cards.nth(1).locator(".crop-box")).to_be_hidden()
        page.keyboard.press("v")
        expect(cards.nth(1).locator(".crop-box")).to_be_visible()

        # Whole review: one header toggle hides and restores every zone.
        expect(page.locator("#btnToggleCropZones")).to_have_text("Hide crop zones")
        page.locator("#btnToggleCropZones").click()
        expect(cards.nth(0).locator(".crop-box")).to_be_hidden()
        expect(cards.nth(1).locator(".crop-box")).to_be_hidden()
        expect(page.locator("#btnToggleCropZones")).to_have_text("Show crop zones")
        page.locator("#btnToggleCropZones").click()
        expect(cards.nth(0).locator(".crop-box")).to_be_visible()
        expect(cards.nth(1).locator(".crop-box")).to_be_visible()
        expect(page.locator("#btnToggleCropZones")).to_have_text("Hide crop zones")
        if native_shell:
            cards.nth(1).locator(".name").click()
            page.keyboard.press("e")
            expect(page.locator("#cropEditor")).to_be_visible()
            page.locator("#ceClose").click()
            expect(page.locator("#cropEditor")).to_be_hidden()


@pytest.mark.e2e
def test_crop_level_switch_per_card_bulk_and_apply(
    page, tmp_path: Path, monkeypatch
) -> None:
    """Each card can show its conservative, balanced, or aggressive
    suggestion (pills or 1/2/3), the header select switches the whole
    review, and Crop cuts the level on show."""
    from dedupe.borders import BORDER_LEVELS_SIGNATURE, BORDER_SIGNATURE
    from dedupe.grouping import build_crop_groups
    from dedupe.web import app as web_app_module

    trash = tmp_path / "Trash"

    class _FakeBatch:
        def send(self, src):
            trash.mkdir(parents=True, exist_ok=True)
            target = trash / Path(src).name
            shutil.move(str(src), str(target))
            return target

    monkeypatch.setattr(web_app_module, "TrashBatch", _FakeBatch)
    media = tmp_path / "media"
    media.mkdir()
    records = []
    for index in range(2):
        path = media / f"framed-{index}.png"
        canvas = Image.new("RGB", (320, 240), (0, 0, 0))
        canvas.paste(Image.effect_noise((320, 180), 60).convert("RGB"), (0, 60))
        canvas.save(path)
        stat = path.stat()
        records.append(
            FileRecord(
                path=str(path),
                size=stat.st_size,
                mtime=stat.st_mtime,
                media_type=MediaType.IMAGE,
                extension=".png",
                device=stat.st_dev,
                inode=stat.st_ino,
                mtime_ns=stat.st_mtime_ns,
                width=320,
                height=240,
                border_crop="0,30,320,210,320,240",
                border_signature=BORDER_SIGNATURE,
                border_crop_conservative="0,10,320,230,320,240",
                border_crop_aggressive="0,50,320,190,320,240",
                border_levels_signature=BORDER_LEVELS_SIGNATURE,
            )
        )
    result = ScanResult(
        roots=[str(media)], files=records, groups=build_crop_groups(records)
    )
    app = create_app(result, review_session_path=tmp_path / "review.json")
    app.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hash-cache.sqlite3")

    def zone_top(card) -> float:
        return card.locator(".crop-box").evaluate("el => parseFloat(el.style.top)")

    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        page.locator("#results").wait_for(state="visible", timeout=10_000)
        page.locator('.tab[data-kind="crop"]').click()
        page.locator(".group-item").first.click()
        cards = page.locator("#members .crop-card")
        expect(cards).to_have_count(2)
        # Balanced is the scan default: top 30/240 = 12.5%.
        expect(cards.nth(0).locator('.crop-level-btn[data-level="balanced"]')).to_have_attribute(
            "aria-pressed", "true"
        )
        assert zone_top(cards.nth(0)) == pytest.approx(12.5, abs=0.1)

        # Per-card pill: Aggressive moves only this card's zone.
        with page.expect_response("**/api/crop/level"):
            cards.nth(0).locator('.crop-level-btn[data-level="aggressive"]').click()
        expect(cards.nth(0).locator('.crop-level-btn[data-level="aggressive"]')).to_have_attribute(
            "aria-pressed", "true"
        )
        assert zone_top(cards.nth(0)) == pytest.approx(50 / 240 * 100, abs=0.1)
        assert zone_top(cards.nth(1)) == pytest.approx(12.5, abs=0.1)

        # Keyboard: 1 shows Conservative on the focused card.
        cards.nth(0).locator(".name").click()
        with page.expect_response("**/api/crop/level"):
            page.keyboard.press("1")
        assert zone_top(cards.nth(0)) == pytest.approx(10 / 240 * 100, abs=0.1)

        # Header select: the whole review back to Balanced.
        with page.expect_response("**/api/crop/level"):
            page.locator("#cropLevelAll").select_option("balanced")
        assert zone_top(cards.nth(0)) == pytest.approx(12.5, abs=0.1)

        # Crop cuts the level on show: Aggressive keeps rows 50–190.
        with page.expect_response("**/api/crop/level"):
            cards.nth(0).locator('.crop-level-btn[data-level="aggressive"]').click()
        target = records[0].path
        cards.nth(0).locator(".crop-apply").click()
        expect(cards.nth(0)).to_have_class(re.compile(r"\bcropped\b"))
        with Image.open(target) as cropped:
            assert cropped.size == (320, 140)


@pytest.mark.e2e
def test_crop_zone_can_be_dragged_resized_reset_and_applied(
    page, tmp_path: Path, monkeypatch
) -> None:
    """A suggested crop zone takes pointer input: clicking it selects the
    card (no lightbox), dragging inside it moves it, a corner handle resizes
    it, the moved zone survives a reload, Crop cuts the zone as shown, and
    Reset zone puts the suggestion back."""
    from dedupe.borders import BORDER_SIGNATURE
    from dedupe.grouping import build_crop_groups
    from dedupe.web import app as web_app_module

    trash = tmp_path / "Trash"

    class _FakeBatch:
        def send(self, src):
            trash.mkdir(parents=True, exist_ok=True)
            target = trash / Path(src).name
            count = 1
            while target.exists():
                target = trash / f"{Path(src).stem}_{count}{Path(src).suffix}"
                count += 1
            shutil.move(str(src), str(target))
            return target

    monkeypatch.setattr(web_app_module, "TrashBatch", _FakeBatch)
    media = tmp_path / "media"
    media.mkdir()
    path = media / "framed.png"
    canvas = Image.new("RGB", (320, 240), (0, 0, 0))
    canvas.paste(Image.effect_noise((240, 180), 60).convert("RGB"), (40, 30))
    canvas.save(path)
    stat = path.stat()
    record = FileRecord(
        path=str(path),
        size=stat.st_size,
        mtime=stat.st_mtime,
        media_type=MediaType.IMAGE,
        extension=".png",
        device=stat.st_dev,
        inode=stat.st_ino,
        mtime_ns=stat.st_mtime_ns,
        width=320,
        height=240,
        border_crop="40,30,280,210,320,240",
        border_signature=BORDER_SIGNATURE,
    )
    result = ScanResult(
        roots=[str(media)], files=[record], groups=build_crop_groups([record])
    )
    app = create_app(result, review_session_path=tmp_path / "review.json")
    app.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hash-cache.sqlite3")

    def open_review() -> None:
        page.locator("#results").wait_for(state="visible", timeout=10_000)
        page.locator('.tab[data-kind="crop"]').click()
        page.locator(".group-item").first.click()
        expect(page.locator("#members .crop-card")).to_have_count(1)

    def zone_edges(card) -> tuple[float, float, float, float]:
        """(left, top, width, height) of the zone in picture pixels.

        Both rects are read in one JS call so a page still settling from a
        click cannot shift the frame between the two measurements.
        """
        return tuple(card.evaluate("""(el) => {
          const frame = el.querySelector(".crop-frame").getBoundingClientRect();
          const zone = el.querySelector(".crop-box").getBoundingClientRect();
          return [
            (zone.x - frame.x) / frame.width * 320,
            (zone.y - frame.y) / frame.height * 240,
            zone.width / frame.width * 320,
            zone.height / frame.height * 240,
          ];
        }"""))

    def assert_zone(card, expected: tuple[float, float, float, float]) -> None:
        page.wait_for_function(
            """(wanted) => {
              const el = document.querySelector("#members .crop-card");
              if (!el) return false;
              const frame = el.querySelector(".crop-frame")?.getBoundingClientRect();
              const zone = el.querySelector(".crop-box")?.getBoundingClientRect();
              if (!frame || !zone || !frame.width) return false;
              const actual = [
                (zone.x - frame.x) / frame.width * 320,
                (zone.y - frame.y) / frame.height * 240,
                zone.width / frame.width * 320,
                zone.height / frame.height * 240,
              ];
              return actual.every((got, i) => Math.abs(got - wanted[i]) <= 3);
            }""",
            arg=list(expected),
            timeout=5_000,
        )
        actual = zone_edges(card)
        for got, want in zip(actual, expected):
            assert abs(got - want) <= 3, (actual, expected)

    def drag(card, start, dx: float, dy: float) -> None:
        """Drag by a share of the picture and wait for the zone to be saved."""
        frame = card.locator(".crop-frame").bounding_box()
        assert frame
        page.mouse.move(start[0], start[1])
        page.mouse.down()
        page.mouse.move(
            start[0] + dx * frame["width"], start[1] + dy * frame["height"], steps=8
        )
        with page.expect_response("**/api/crop/adjust") as saved:
            page.mouse.up()
        assert saved.value.ok, saved.value.status

    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        open_review()
        card = page.locator("#members .crop-card").first
        assert_zone(card, (40, 30, 240, 180))

        # Clicking the zone selects its card instead of opening the lightbox.
        zone = card.locator(".crop-box").bounding_box()
        assert zone
        page.mouse.click(zone["x"] + zone["width"] / 2, zone["y"] + zone["height"] / 2)
        expect(page.locator("#lightbox")).to_be_hidden()
        expect(card).to_have_class(re.compile(r"\bfocused\b"))
        assert_zone(card, (40, 30, 240, 180))
        expect(card.locator(".crop-reset")).to_have_count(0)

        # Dragging inside the zone moves it 10% of the picture down-right.
        zone = card.locator(".crop-box").bounding_box()
        assert zone
        drag(card, (zone["x"] + zone["width"] / 2, zone["y"] + zone["height"] / 2), 0.1, 0.1)
        expect(page.locator("#lightbox")).to_be_hidden()
        expect(card.locator(".crop-reset")).to_be_visible()
        assert_zone(card, (72, 54, 240, 180))
        expect(card.locator(".evidence")).to_contain_text("Adjusted zone")

        # The south-east handle resizes: 10% smaller, top-left unmoved.
        card.hover()
        handle = card.locator(".crop-handle.se").bounding_box()
        assert handle
        drag(card, (handle["x"] + handle["width"] / 2, handle["y"] + handle["height"] / 2), -0.1, -0.1)
        expect(card.locator(".crop-reset")).to_be_visible()
        assert_zone(card, (72, 54, 208, 156))

        # The moved zone is the server's, not just this page's.
        page.reload(wait_until="domcontentloaded")
        open_review()
        card = page.locator("#members .crop-card").first
        assert_zone(card, (72, 54, 208, 156))

        # Reset brings the suggestion back.
        card.locator(".crop-reset").click()
        expect(card.locator(".crop-reset")).to_have_count(0)
        assert_zone(card, (40, 30, 240, 180))

        # Crop cuts the zone as last adjusted, and Undo restores the file.
        card.hover()
        handle = card.locator(".crop-handle.se").bounding_box()
        assert handle
        drag(card, (handle["x"] + handle["width"] / 2, handle["y"] + handle["height"] / 2), -0.1, -0.1)
        expect(card.locator(".crop-reset")).to_be_visible()
        card.locator(".crop-apply").click()
        expect(card).to_have_class(re.compile(r"\bcropped\b"))
        with Image.open(path) as cropped:
            assert abs(cropped.size[0] - 208) <= 3
            assert abs(cropped.size[1] - 156) <= 3
        card.locator(".crop-undo").click()
        expect(card).to_have_class(re.compile(r"\bpending\b"))
        with Image.open(path) as restored:
            assert restored.size == (320, 240)

        # Keyboard: a focused zone moves with arrows and resizes with
        # Shift+arrows (the restored zone is the applied 208x156 one).
        # Undo can still be settling the frame layout. Use a real, hit-tested
        # pointer click rather than coordinates sampled before that movement.
        card.locator(".crop-box").click()
        with page.expect_response("**/api/crop/adjust") as saved:
            for _ in range(3):
                page.keyboard.press("ArrowRight")
            for _ in range(2):
                page.keyboard.press("Shift+ArrowRight")
        assert saved.value.ok, saved.value.status
        assert_zone(card, (49, 30, 214, 156))


@pytest.mark.e2e
def test_all_files_lightbox_sifts_across_pages_sorts_and_reveals(
    page, tmp_path: Path
) -> None:
    """The Files lightbox ignores the 50-card page edge; sorting and Reveal work mid-sift."""
    media = tmp_path / "media"
    media.mkdir()
    records = []
    for index in range(55):
        # One deliberately larger file so "Largest first" has a clear winner.
        dimensions = (64, 64) if index == 7 else (16, 16)
        path = media / f"file-{index:02d}.png"
        Image.new("RGB", dimensions, (index % 256, 100, 150)).save(path)
        stat = path.stat()
        records.append(
            FileRecord(
                path=str(path),
                size=stat.st_size,
                mtime=stat.st_mtime + index,
                media_type=MediaType.IMAGE,
                extension=".png",
                device=stat.st_dev,
                inode=stat.st_ino,
                mtime_ns=stat.st_mtime_ns,
            )
        )
    result = ScanResult(roots=[str(media)], files=records, groups=[])
    app = create_app(result, review_session_path=tmp_path / "review.json")
    app.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hash-cache.sqlite3")

    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        page.locator("#results").wait_for(state="visible", timeout=10_000)
        page.get_by_role("tab", name="Files 55").click()
        page.locator(".group-item").first.click()
        page.locator("#members .triage-card").first.wait_for(state="visible")
        # The grid still pages at 50…
        assert page.locator("#members .card").count() == 50
        expect(page.locator("#memberPagination .member-page-summary")).to_have_text(
            "1–50 of 55"
        )

        # …but the lightbox sifts the whole group without stopping at the edge.
        page.locator("#members .card-actions .enlarge-candidate").first.click()
        page.locator("#lightbox").wait_for(state="visible")
        expect(page.locator("#lbCounter")).to_have_text("1 / 55")
        for _ in range(50):
            page.keyboard.press("ArrowRight")
        expect(page.locator("#lbCounter")).to_have_text("51 / 55")
        victim = Path(page.locator("#lbMeta").inner_text())
        page.keyboard.press("d")
        page.locator("#toast").filter(has_text="Moved").wait_for()
        assert not victim.exists()
        expect(page.locator("#lbCounter")).to_have_text("51 / 54")

        # Undo with the lightbox still open jumps back to the restored file.
        # (The toast renders under the overlay, so click it via the DOM.)
        page.evaluate("document.querySelector('#toastAction').click()")
        page.locator("#toast").filter(has_text="restored").wait_for()
        assert victim.exists()
        expect(page.locator("#lbCounter")).to_have_text("51 / 55")
        expect(page.locator("#lbMeta")).to_contain_text(victim.name)
        page.keyboard.press("Escape")
        page.locator("#lightbox").wait_for(state="hidden")

        # Largest first surfaces the space hog.
        page.locator("#memberSort").select_option("largest")
        expect(page.locator("#members .card .name").first).to_have_text("file-07.png")

        # `r` reveals the current file in Finder without leaving the lightbox.
        revealed: list[str] = []

        def fake_reveal(route) -> None:
            revealed.append(route.request.url)
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"path": "x", "exists": true}',
            )

        page.route("**/api/reveal*", fake_reveal)
        page.locator("#members .card-actions .enlarge-candidate").first.click()
        page.locator("#lightbox").wait_for(state="visible")
        expect(page.locator("#lbMeta")).to_contain_text("file-07.png")
        page.keyboard.press("r")
        for _ in range(50):
            if revealed:
                break
            page.wait_for_timeout(100)
        assert revealed and "file-07.png" in revealed[0] and "open=1" in revealed[0]
        page.keyboard.press("Escape")
        page.locator("#lightbox").wait_for(state="hidden")


@pytest.mark.e2e
@pytest.mark.parametrize("kind", ["all_files", "faces", "no_humans", "similar"])
def test_results_scroll_batches_and_single_group_next(page, tmp_path: Path, kind: str) -> None:
    """Scrolling appends 50 without replacing cards; sorting resets the batch."""
    media = tmp_path / "media"
    media.mkdir()
    records = []
    for index in range(105):
        path = media / f"file-{index:03d}.png"
        Image.new("RGB", (16, 16), (index % 256, 100, 150)).save(path)
        stat = path.stat()
        records.append(
            FileRecord(
                path=str(path),
                size=stat.st_size,
                mtime=stat.st_mtime + index,
                media_type=MediaType.IMAGE,
                extension=".png",
                device=stat.st_dev,
                inode=stat.st_ino,
                mtime_ns=stat.st_mtime_ns,
            )
        )
    groups = [] if kind == "all_files" else [ReviewGroup(
        id="scroll-review", kind=GroupKind(kind), media_type=MediaType.IMAGE,
        members=records, suggested_keep=records[0].path if kind == "similar" else None,
    )]
    result = ScanResult(roots=[str(media)], files=records, groups=groups)
    app = create_app(result, review_session_path=tmp_path / "review.json")
    app.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hash-cache.sqlite3")

    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        page.locator("#results").wait_for(state="visible", timeout=10_000)
        page.locator(f'.tab[data-kind="{kind}"]').click()
        page.locator(".group-item").first.click()
        # The tab may already display this group's first batch. Wait for the
        # explicit selection to finish before testing scroll-only DOM identity.
        page.wait_for_function("""async () => {
          const {state} = await import('/static/state.js');
          return state.pendingGroupFocus === null;
        }""")
        if kind == "similar":
            page.locator("#btnSimilarView").click()
        page.locator("#members .card").first.wait_for(state="visible")
        expect(page.locator("#members .card")).to_have_count(50)
        expect(page.locator("#memberPagination .member-page-summary")).to_have_text(
            "1–50 of 105"
        )

        expect(page.locator(".member-next:visible")).to_have_count(0)
        expect(page.locator(".member-prev:visible")).to_have_count(0)
        page.evaluate("window.firstCard = document.querySelector('#members .card')")
        page.locator("#memberPaginationBottom").scroll_into_view_if_needed()
        expect(page.locator("#members .card")).to_have_count(100)
        expect(page.locator("#memberPagination .member-page-summary")).to_have_text(
            "1–100 of 105"
        )
        assert page.evaluate("window.firstCard === document.querySelector('#members .card')")
        page.locator("#memberPaginationBottom").scroll_into_view_if_needed()
        expect(page.locator("#members .card")).to_have_count(105)
        expect(page.locator("#members .card .name").last).to_have_text("file-104.png")
        expect(page.locator("#memberPaginationBottom")).to_be_hidden()
        assert len(set(page.locator("#members .card").evaluate_all(
            "cards => cards.map(card => card.dataset.path)"
        ))) == 105

        # Newly appended previews use the full list's indices. Triage
        # pictures trash on click, so they enlarge from their Enlarge
        # button; a Similar picture still opens the lightbox directly.
        if kind == "similar":
            page.locator("#members .thumb-wrap").nth(100).click()
        else:
            page.locator("#members .card").nth(100).hover()
            page.locator("#members .card-actions .enlarge-candidate").nth(100).click()
        expect(page.locator("#lbCounter")).to_have_text("101 / 105")
        page.keyboard.press("Escape")
        if kind == "similar":
            # Old and new batches share the latest selection, not stale closures.
            checks = page.locator("#members .sel-cb")
            checks.nth(1).check()
            checks.nth(99).check()
            checks.nth(1).uncheck()
            expect(checks.nth(99)).to_be_checked()

        # With a single group needing attention, Next leaves loaded cards alone.
        page.locator("#btnNextReview").click()
        page.locator("#toast").filter(
            has_text="Already showing the only group that needs attention"
        ).wait_for(state="visible")
        expect(page.locator("#members .card")).to_have_count(105)

        if kind in ("all_files", "faces"):
            page.locator("#memberSort").select_option("newest")
            expect(page.locator("#members .card .name").first).to_have_text("file-104.png")
        else:
            # Reopening the group starts a fresh 50-card list.
            page.locator(".group-item").first.click()
        expect(page.locator("#memberPagination .member-page-summary")).to_have_text(
            "1–50 of 105"
        )
        expect(page.locator("#members .card")).to_have_count(50)

    assert page_errors == []


@pytest.mark.e2e
def test_exact_copy_list_shows_every_copy_and_keeps_selection(page, tmp_path: Path) -> None:
    """Exact groups render the keeper-picker copy list — every copy in one
    scrollable list, no paging — and per-copy picks update the selection."""
    media = tmp_path / "media"
    media.mkdir()
    first = media / "file-00.png"
    Image.new("RGB", (16, 16), (25, 100, 180)).save(first)
    records = []
    for index in range(55):
        path = media / f"file-{index:02d}.png"
        if index:
            shutil.copyfile(first, path)
        stat = path.stat()
        records.append(
            FileRecord(
                path=str(path),
                size=stat.st_size,
                mtime=stat.st_mtime + index,
                media_type=MediaType.IMAGE,
                extension=".png",
                device=stat.st_dev,
                inode=stat.st_ino,
                mtime_ns=stat.st_mtime_ns,
            )
        )
    group = ReviewGroup(
        id="exact-1",
        kind=GroupKind.EXACT,
        media_type=MediaType.IMAGE,
        members=records,
        selected_for_removal=[record.path for record in records[1:]],
        suggested_keep=records[0].path,
    )
    result = ScanResult(roots=[str(media)], files=records, groups=[group])
    app = create_app(result, review_session_path=tmp_path / "review.json")
    app.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hash-cache.sqlite3")

    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        page.locator("#results").wait_for(state="visible", timeout=10_000)
        page.get_by_role("tab", name="Exact 1").click()
        page.locator(".group-item").first.click()
        page.locator("#members .copy-row").first.wait_for(state="visible")
        expect(page.locator("#members .copy-row")).to_have_count(55)
        expect(page.locator("#memberPagination")).to_be_hidden()
        # The suggested keeper stays; every other copy is marked for removal.
        expect(page.locator("#members .copy-row.keep")).to_have_count(1)
        expect(page.locator("#members .copy-row.selected")).to_have_count(54)

        # Unchecking a pick keeps the copy list stable — it re-renders in
        # place rather than paging.
        page.locator("#members .copy-row .sel-cb").nth(1).click()
        expect(page.locator("#groupSelectionSummary")).to_have_text(
            "53 of 55 selected for removal"
        )
        expect(page.locator("#members .copy-row")).to_have_count(55)
        expect(page.locator("#members .copy-row .sel-cb").nth(1)).not_to_be_checked()
        expect(page.locator("#members .copy-row.keep")).to_have_count(2)

        # The lightbox sifts the whole group.
        page.locator("#members .thumb-wrap").first.click()
        page.locator("#lightbox").wait_for(state="visible")
        expect(page.locator("#lbCounter")).to_have_text("1 / 55")
        for _ in range(50):
            page.keyboard.press("ArrowRight")
        expect(page.locator("#lbCounter")).to_have_text("51 / 55")
        page.keyboard.press("Escape")
        page.locator("#lightbox").wait_for(state="hidden")

    assert page_errors == []


@pytest.mark.e2e
def test_a_shortcut_opens_action_sheet_and_enter_respects_focus(
    page, live_dedupe_server: str, duplicate_images: Path
) -> None:
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.locator("#paths").fill(str(duplicate_images))
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)
    page.locator("#toast").filter(has_text="Done").wait_for(state="visible")
    page.locator(".group-item").first.click()
    page.locator("#members .card").first.wait_for(state="visible")

    # `a` opens the same Trash preview sheet as the primary action-bar button.
    page.keyboard.press("a")
    page.locator("#modalBackdrop").wait_for(state="visible")

    # The sheet opens with focus on Cancel (the safe default), so a stray Enter
    # cancels instead of confirming — nothing moves.
    assert page.evaluate("document.activeElement.id") == "modalCancel"
    page.keyboard.press("Enter")
    page.locator("#modalBackdrop").wait_for(state="hidden")
    page.wait_for_timeout(500)
    assert sorted(path.name for path in duplicate_images.iterdir()) == [
        "duplicate.png",
        "keeper.png",
    ]

    # Enter confirms only when the Confirm button itself has focus.
    page.locator("#btnTrashExact").click()
    page.locator("#modalBackdrop").wait_for(state="visible")
    page.locator("#modalConfirm").focus()
    assert page.evaluate("document.activeElement.id") == "modalConfirm"
    page.keyboard.press("Enter")
    # "1 ok" is the execute result, not the earlier "Done — …" scan-complete toast.
    page.locator("#toast").filter(has_text="1 ok").wait_for(state="visible")
    assert len(list(duplicate_images.iterdir())) == 1
    assert page_errors == []


@pytest.mark.e2e
def test_keyboard_help_lists_a_shortcut(page, live_dedupe_server: str) -> None:
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.keyboard.press("?")
    page.locator("#helpBackdrop").wait_for(state="visible")
    expect(
        page.locator("#helpBackdrop .shortcuts dt").get_by_text("a", exact=True)
    ).to_be_visible()
    expect(page.locator("#helpBackdrop .shortcuts")).to_contain_text("Preview Trash")
    page.keyboard.press("Escape")
    page.locator("#helpBackdrop").wait_for(state="hidden")
    assert page_errors == []


@pytest.mark.e2e
def test_lightbox_shows_metadata_and_toggles_selection(
    page, live_dedupe_server: str, duplicate_images: Path
) -> None:
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.locator("#paths").fill(str(duplicate_images))
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)
    page.locator(".group-item").first.click()
    page.locator("#members .card").first.wait_for(state="visible")
    assert page.locator("#members .card.selected").count() == 1

    # Open the lightbox on the selected (marked-for-removal) card.
    selected_name = page.locator("#members .card.selected .name").inner_text()
    page.locator("#members .card.selected .thumb-wrap").click()
    page.locator("#lightbox").wait_for(state="visible")

    # The lightbox shows the file's metadata, not just its path.
    expect(page.locator("#lbMeta")).to_contain_text(selected_name)
    expect(page.locator("#lbDetails")).to_contain_text("48×32")
    expect(page.locator("#lbDetails")).to_contain_text("B")

    # The removal toggle reflects and changes the group selection.
    const_select = page.locator("#lbSelect")
    expect(const_select).to_be_visible()
    expect(const_select).to_have_attribute("aria-pressed", "true")
    expect(const_select).to_have_text("Marked for removal")
    const_select.click()
    expect(const_select).to_have_attribute("aria-pressed", "false")
    expect(page.locator("#members .card.selected")).to_have_count(0)

    # `d` toggles removal for duplicate groups (it is not a no-op here).
    page.keyboard.press("d")
    expect(const_select).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#members .card.selected")).to_have_count(1)
    # The group always keeps one file; the keeper card is never selected away.
    expect(page.locator("#members .card.keep")).to_have_count(1)

    page.keyboard.press("Escape")
    page.locator("#lightbox").wait_for(state="hidden")
    assert page_errors == []


@pytest.mark.e2e
@pytest.mark.parametrize("viewport", [(1280, 800), (1000, 500), (390, 844)])
@pytest.mark.parametrize("dimensions", [(1600, 900), (900, 1600), (2400, 400)])
@pytest.mark.parametrize("kind", ["image", "compare", "video"])
def test_lightbox_fits_media_without_cropping(
    page, live_dedupe_server: str, tmp_path: Path, viewport, dimensions, kind
) -> None:
    """Media fits the space left by controls, including wrapped mobile text."""
    width, height = dimensions
    image_path = tmp_path / "preview.png"
    image = Image.new("RGB", dimensions, "steelblue")
    # Distinct edges make clipping visible in browser screenshots.
    from PIL import ImageDraw

    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, width - 1, height - 1), outline="gold", width=12)
    image.save(image_path)
    page.route("**/api/thumbnail?*", lambda route: route.fulfill(path=image_path))
    if kind == "video":
        if not shutil.which("ffmpeg"):
            pytest.skip("ffmpeg is required for the video layout fixture")
        video_path = tmp_path / "preview.webm"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-loop", "1", "-i", str(image_path),
             "-t", "1", "-r", "1", "-c:v", "libvpx", str(video_path)],
            check=True, capture_output=True, timeout=30,
        )
        page.route("**/api/media?*", lambda route: route.fulfill(path=video_path))

    page.set_viewport_size({"width": viewport[0], "height": viewport[1]})
    page.emulate_media(reduced_motion="reduce")
    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.evaluate("""async ({kind, width, height}) => {
        const {state} = await import('/static/state.js');
        const {openLightbox} = await import('/static/lightbox.js');
        state.lightboxItems = [{
            path: '/photos/a-long-folder-name/another-folder/portrait-or-landscape-preview.png',
            mediaType: kind === 'video' ? 'video' : 'image',
            kind: kind === 'compare' ? 'similar' : 'all_files',
            keeper: '/photos/keeper.png', width, height, size: 123456,
        }];
        openLightbox(0);
    }""", {"kind": kind, "width": width, "height": height})
    selector = "#lbVideo" if kind == "video" else "#lbImage"
    page.wait_for_function("""selector => {
        const media = document.querySelector(selector);
        return media.tagName === 'VIDEO' ? media.readyState >= 2 : media.naturalWidth > 0;
    }""", arg=selector)
    media = page.locator(selector)
    box = media.bounding_box()
    assert box is not None
    assert box["width"] / box["height"] == pytest.approx(width / height, rel=0.01)
    assert box["width"] > 0 and box["height"] > 0
    for target in [selector, "#lbMeta", "#lbReveal", "#lbClose"]:
        bounds = page.locator(target).bounding_box()
        assert bounds is not None
        assert bounds["x"] >= 0 and bounds["y"] >= 0
        assert bounds["x"] + bounds["width"] <= viewport[0] + 1
        assert bounds["y"] + bounds["height"] <= viewport[1] + 1
    tools = page.locator("#lbVideoTools" if kind == "video" else "#lbStageTools")
    assert box["y"] + box["height"] <= tools.bounding_box()["y"]
    expect(media).to_have_css("border-radius", "0px")
    expect(media).to_have_css("box-shadow", "none")
    if kind == "compare":
        expect(page.locator("#lbKeeperImage")).to_be_visible()
        expect(page.locator("#lbCompareTools")).to_be_visible()
    if kind == "image":
        page.locator("#lbZoom").click()
        expect(media).to_have_attribute("src", re.compile(r"variant=full"))
        stack = page.locator("#lbImageStack")
        assert stack.evaluate("""el =>
            el.scrollHeight > el.clientHeight || el.scrollWidth > el.clientWidth
        """)
        assert stack.bounding_box()["y"] + stack.bounding_box()["height"] <= (
            tools.bounding_box()["y"]
        )
        page.locator("#lbZoom").click()
        expect(media).to_have_attribute("src", re.compile(r"variant=preview"))


@pytest.mark.e2e
def test_lightbox_zoom_swaps_to_full_resolution(
    page, live_dedupe_server: str, duplicate_images: Path
) -> None:
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.locator("#paths").fill(str(duplicate_images))
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)
    page.locator(".group-item").first.click()
    page.locator("#members .card .thumb-wrap").first.click()
    page.locator("#lightbox").wait_for(state="visible")

    expect(page.locator("#lbZoom")).to_be_visible()
    page.keyboard.press("z")
    expect(page.locator("#lbImageStack")).to_have_class("lb-image-stack zoomed")
    expect(page.locator("#lbZoom")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#lbImage")).to_have_attribute("src", re.compile(r"variant=full"))

    page.keyboard.press("z")
    expect(page.locator("#lbImageStack")).not_to_have_class("lb-image-stack zoomed")
    page.keyboard.press("Escape")
    page.locator("#lightbox").wait_for(state="hidden")
    assert page_errors == []


@pytest.mark.e2e
def test_error_toasts_persist_until_dismissed(
    page, live_dedupe_server: str, duplicate_images: Path
) -> None:
    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.locator("#paths").fill(str(duplicate_images))
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)
    page.locator(".group-item").first.click()
    page.locator("#members .card").first.wait_for(state="visible")

    page.route(
        "**/api/selection",
        lambda route: route.fulfill(
            status=500, content_type="application/json", body='{"error": "boom"}'
        ),
    )
    page.locator("#members .sel-cb").first.click()
    page.locator("#toast").filter(has_text="boom").wait_for(state="visible")
    # An error must not vanish on a timer (plain toasts dismiss in ~3.4 s).
    page.wait_for_timeout(4200)
    expect(page.locator("#toast").filter(has_text="boom")).to_be_visible()
    page.locator("#toastDismiss").click()
    page.locator("#toast").wait_for(state="hidden")


@pytest.mark.e2e
def test_tabs_and_group_list_are_keyboard_navigable(
    page, live_dedupe_server: str, duplicate_images: Path
) -> None:
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.locator("#paths").fill(str(duplicate_images))
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)

    # Arrow keys move between tabs (roving tabindex, activate on move).
    # Each switch reloads the list asynchronously; the filtered-count text is
    # written synchronously inside that reload, so it is the settle signal.
    page.locator('.tab[data-kind="all"]').focus()
    page.keyboard.press("ArrowRight")
    assert page.evaluate("document.activeElement.dataset.kind") == "exact"
    expect(page.locator('.tab[data-kind="exact"]')).to_have_attribute("aria-selected", "true")
    expect(page.locator("#filteredCount")).to_have_text("1 of 1 groups shown")
    page.keyboard.press("ArrowRight")
    assert page.evaluate("document.activeElement.dataset.kind") == "similar"
    expect(page.locator("#filteredCount")).to_have_text("0 of 0 groups shown")
    page.keyboard.press("Home")
    assert page.evaluate("document.activeElement.dataset.kind") == "all"
    expect(page.locator("#filteredCount")).to_have_text("2 of 2 groups shown")
    # The auto-select marks its group item active synchronously at start; once
    # it exists, a j-initiated selection supersedes it and lands the focus.
    page.locator(".group-item.active").wait_for(state="attached")

    # j/k navigation moves real focus onto the group items (selection is
    # async — poll until focus lands). wait_for_function's string predicate
    # needs eval, which the app's CSP forbids; page.evaluate is unaffected.
    page.keyboard.press("j")
    focused = False
    for _ in range(50):
        focused = page.evaluate("document.activeElement?.classList?.contains('group-item')")
        if focused:
            break
        page.wait_for_timeout(100)
    assert focused
    assert page.evaluate(
        "document.activeElement.getAttribute('aria-current')"
    ) == "true"
    assert page_errors == []


@pytest.mark.e2e
def test_review_action_shortcut_and_card_reveal_from_the_keyboard(
    page, live_dedupe_server: str, duplicate_images: Path
) -> None:
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.locator("#optLowResolution").check(force=True)
    page.locator("#paths").fill(str(duplicate_images))
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)

    # Stage one Low-res deletion, then open its action from the keyboard.
    page.locator('.tab[data-kind="low_resolution"]').click()
    expect(page.locator(".group-item")).to_have_count(1)
    page.locator(".group-item").click()
    page.locator("#members .decision-card").wait_for(state="visible")
    page.keyboard.press("ArrowLeft")
    expect(page.locator("#detailMeta")).to_contain_text("1 marked Delete")
    expect(page.locator("#btnTrashReview")).to_be_enabled()

    page.keyboard.press("Shift+D")
    page.locator("#modalBackdrop").wait_for(state="visible")
    expect(page.locator("#modalTitle")).to_have_text(
        "Delete all selected Low-res + Random review files?"
    )
    page.locator("#modalCancel").click()
    page.locator("#modalBackdrop").wait_for(state="hidden")

    # r on a focused card fires the same Reveal request as the card's button.
    reveal_requests: list[str] = []
    page.route(
        "**/api/reveal*",
        lambda route: (
            reveal_requests.append(route.request.url),
            route.fulfill(status=200, content_type="application/json", body="{}"),
        ),
    )
    page.locator('.tab[data-kind="exact"]').click()
    expect(page.locator(".group-item")).to_have_count(1)
    page.locator(".group-item").click()
    page.locator("#members .card").first.wait_for(state="visible")
    page.keyboard.press("ArrowRight")
    page.locator("#members .card.focused").wait_for(state="attached")
    page.keyboard.press("r")
    expect(page.locator("#members .card.focused")).to_have_count(1)
    for _ in range(50):
        if reveal_requests:
            break
        page.wait_for_timeout(100)
    assert len(reveal_requests) == 1
    assert "open=1" in reveal_requests[0]
    assert page_errors == []


@pytest.mark.e2e
def test_scan_setup_hints_and_exclusion_check(
    page, live_dedupe_server: str, tmp_path: Path
) -> None:
    folder_a = tmp_path / "a"
    folder_b = tmp_path / "b"
    folder_a.mkdir()
    folder_b.mkdir()
    Image.new("RGB", (48, 32), (25, 100, 180)).save(folder_a / "a.png")
    Image.new("RGB", (48, 32), (25, 100, 180)).save(folder_b / "b.png")

    page.goto(live_dedupe_server, wait_until="domcontentloaded")

    # All folders are compared together by default. Opting into separate
    # scans surfaces the warning beside the paths.
    expect(page.locator("#crossFolderHint")).to_be_hidden()
    page.locator("#paths").fill(f"{folder_a}, {folder_b}")
    expect(page.locator("#crossFolderHint")).to_be_hidden()
    # Chip checkboxes are visually hidden behind their label; force the toggle.
    page.locator("#optParallel").check(force=True)
    expect(page.locator("#crossFolderHint")).to_be_visible()
    page.locator("#optParallel").uncheck(force=True)
    expect(page.locator("#crossFolderHint")).to_be_hidden()

    # The exclusion check reports what each glob matches, flagging dead ones.
    page.locator("#exclusions").fill("a*, zzz-*")
    page.locator("#btnCheckExclusions").click()
    expect(page.locator("#exclusionsCheckResult")).to_contain_text("✓ a*")
    expect(page.locator("#exclusionsCheckResult")).to_contain_text("zzz-* — matches nothing")


@pytest.mark.e2e
def test_empty_path_scan_is_rejected(page, live_dedupe_server: str) -> None:
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    page.goto(live_dedupe_server, wait_until="domcontentloaded")

    # Empty field: the client refuses before any request leaves the browser.
    page.locator("#btnScan").click()
    expect(page.locator("#toastMessage")).to_have_text("Enter at least one folder path")
    assert page.evaluate("document.activeElement.id") == "paths"
    assert page.locator("#results").is_hidden()
    assert page.locator("#emptyState").is_visible()
    assert page.locator("#progressWrap").is_hidden()
    assert page.locator(".group-item").count() == 0

    # Whitespace-only input trims to the same refusal.
    page.locator("#paths").fill("   ")
    page.locator("#btnScan").click()
    expect(page.locator("#toastMessage")).to_have_text("Enter at least one folder path")
    assert page.locator("#results").is_hidden()

    # The server-side guard carries the checklist's "paths required" error.
    token = page.evaluate("document.querySelector('meta[name=dedupe-token]').content")
    response = page.request.post(
        f"{live_dedupe_server}/api/scan",
        data={"paths": []},
        headers={"X-Dedupe-Token": token},
    )
    assert response.status == 400
    assert response.json()["error"] == "paths required"
    assert page.locator("#results").is_hidden()
    assert page_errors == []


@pytest.mark.e2e
def test_attention_navigation_and_space_u_shortcuts(
    page, live_dedupe_server: str, duplicate_images: Path
) -> None:
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.locator("#optLowResolution").check(force=True)
    page.locator("#paths").fill(str(duplicate_images))
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)
    page.locator("#toast").filter(has_text="Done").wait_for(state="visible")
    page.locator("#toast").wait_for(state="hidden", timeout=10_000)

    # The Exact tab's one group is complete under the suggested selection, so
    # no shown group needs attention — ] says so instead of moving.
    page.locator('.tab[data-kind="exact"]').click()
    expect(page.locator(".group-item")).to_have_count(1)
    page.keyboard.press("]")
    expect(page.locator("#toastMessage")).to_have_text("No shown groups need attention")

    # Space toggles the focused card's checkbox; u restores the suggestion.
    page.locator(".group-item").click()
    page.locator("#members .card").first.wait_for(state="visible")
    expect(page.locator("#members .card.selected")).to_have_count(1)
    selected_index = page.evaluate(
        "[...document.querySelectorAll('#members .card')]"
        ".findIndex((card) => card.classList.contains('selected'))"
    )
    page.keyboard.press("ArrowRight")
    if selected_index == 0:
        # Keeper-ranking tie edge: the selected card is the first one.
        page.keyboard.press("ArrowLeft")
    page.locator("#members .card.focused").wait_for(state="attached")
    assert page.evaluate(
        "document.querySelector('#members .card.focused').classList.contains('selected')"
    )
    page.keyboard.press("Space")
    expect(page.locator("#members .sel-cb:checked")).to_have_count(0)
    expect(page.locator("#members .card.selected")).to_have_count(0)
    assert not page.evaluate(
        "document.querySelector('#members .card.focused .sel-cb').checked"
    )
    page.keyboard.press("u")
    page.locator("#toast").filter(has_text="Suggested selection applied").wait_for(
        state="visible"
    )
    expect(page.locator("#members .card.selected")).to_have_count(1)
    expect(page.locator("#members .card.keep")).to_have_count(1)
    assert not page.evaluate(
        "document.querySelector('#members .card.keep .sel-cb').checked"
    )

    # The unreviewed Low-res group needs attention: ] lands on it, and with a
    # single candidate the next ] wraps back onto the same group. (Exact and
    # Low-res both list one group, so the badge — not the count — proves the
    # tab's list has re-rendered.)
    page.locator('.tab[data-kind="low_resolution"]').click()
    page.locator(".group-item .badge.low_resolution").wait_for(state="attached")
    for _ in range(2):
        page.keyboard.press("]")
        focused = False
        for _ in range(50):
            focused = page.evaluate(
                "document.activeElement?.classList?.contains('group-item')"
            )
            if focused:
                break
            page.wait_for_timeout(100)
        assert focused
        assert page.evaluate(
            "document.activeElement.getAttribute('aria-current')"
        ) == "true"
        # innerText is CSS-uppercased; textContent carries the raw badge text.
        assert "low-res" in page.evaluate("document.activeElement.textContent")
    assert page_errors == []


@pytest.mark.e2e
def test_results_fill_the_window_with_independently_scrolling_panes(
    page, live_dedupe_server: str, duplicate_images: Path
) -> None:
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    page.set_viewport_size({"width": 1280, "height": 720})

    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    _disable_exact_detection(page)
    page.locator("#paths").fill(str(duplicate_images))
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)

    # Desktop window: the page itself never scrolls; the sidebar list and the
    # detail pane scroll on their own and the footer is the last row.
    assert page.evaluate("document.documentElement.scrollHeight <= innerHeight + 1")
    assert page.evaluate("getComputedStyle(document.getElementById('main')).overflowY") == "auto"
    assert page.evaluate("getComputedStyle(document.getElementById('groupList')).overflowY") == "auto"
    assert page.evaluate("getComputedStyle(document.getElementById('actionBar')).position") == "static"
    # The folded scan bar keeps the one-line summary, not the finished bar.
    expect(page.locator("#scanPanel")).to_have_class(re.compile(r"\bcollapsed\b"))
    expect(page.locator("#progressMsg")).to_be_visible()
    expect(page.locator("#progressBar")).to_be_hidden()

    # A small window keeps the ordinary scrolling page and floating footer.
    page.set_viewport_size({"width": 800, "height": 720})
    assert page.evaluate("getComputedStyle(document.getElementById('main')).overflowY") != "auto"
    assert page_errors == []


@pytest.mark.e2e
def test_lightbox_enter_wrap_focus_trap_and_esc(
    page, live_dedupe_server: str, duplicate_images: Path
) -> None:
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.locator("#paths").fill(str(duplicate_images))
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)
    page.locator(".group-item").first.click()
    page.locator("#members .card").first.wait_for(state="visible")
    expect(page.locator("#members .card.selected")).to_have_count(1)

    # → focuses a member card; Enter opens the lightbox on it and focus moves
    # inside the overlay (onto the close control).
    page.keyboard.press("ArrowRight")
    page.locator("#members .card.focused").wait_for(state="attached")
    page.keyboard.press("Enter")
    page.locator("#lightbox").wait_for(state="visible")
    assert page.evaluate(
        "document.getElementById('lightbox').contains(document.activeElement)"
    )
    assert page.evaluate("document.activeElement.id") == "lbClose"

    # The lightbox opened on the second of two members; → wraps past the end.
    expect(page.locator("#lbCounter")).to_have_text("2 / 2")
    page.keyboard.press("ArrowRight")
    expect(page.locator("#lbCounter")).to_have_text("1 / 2")
    page.keyboard.press("ArrowRight")
    expect(page.locator("#lbCounter")).to_have_text("2 / 2")

    # Tab stays trapped inside the overlay no matter how often it cycles.
    for _ in range(6):
        page.keyboard.press("Tab")
        assert page.evaluate(
            "document.getElementById('lightbox').contains(document.activeElement)"
        )

    # Escape closes without side effects and returns focus to the card that
    # opened the lightbox; selections are untouched.
    page.keyboard.press("Escape")
    page.locator("#lightbox").wait_for(state="hidden")
    assert page.evaluate(
        "document.activeElement?.classList?.contains('thumb-wrap')"
    )
    assert page.evaluate(
        "document.activeElement.closest('.card')?.classList?.contains('focused')"
    )
    expect(page.locator("#members .card.selected")).to_have_count(1)
    assert page_errors == []


@pytest.mark.e2e
def test_stale_preview_re_previews_on_confirm(
    page, live_dedupe_server: str, duplicate_images: Path
) -> None:
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.locator("#paths").fill(str(duplicate_images))
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)
    page.locator(".group-item").first.click()
    page.locator("#members .card").first.wait_for(state="visible")
    # Let the scan's own "Done" toast clear so it cannot swallow the click.
    page.locator("#toast").wait_for(state="hidden", timeout=10_000)

    page.locator("#btnTrashExact").click()
    page.locator("#modalBackdrop").wait_for(state="visible")
    expect(page.locator("#modalTitle")).to_have_text("Delete all selected exact matches?")
    assert "preview valid for" in page.locator("#modalValidity").inner_text()

    # A second tab on the same session moves the selection to the other file
    # behind the open sheet (deselect the pick, then select the sibling).
    tab2 = page.context.new_page()
    tab2_errors: list[str] = []
    tab2.on("pageerror", lambda error: tab2_errors.append(str(error)))
    tab2.goto(live_dedupe_server, wait_until="domcontentloaded")
    tab2.locator("#results").wait_for(state="visible", timeout=10_000)
    tab2.locator(".group-item").first.click()
    tab2.locator("#members .card").first.wait_for(state="visible")
    selected_index = tab2.evaluate(
        "[...document.querySelectorAll('#members .card')]"
        ".findIndex((card) => card.classList.contains('selected'))"
    )
    tab2.locator("#members .card.selected .sel-cb").click()
    expect(tab2.locator("#members .sel-cb:checked")).to_have_count(0)
    expect(tab2.locator("#groupSelectionSummary")).to_have_text("0 of 2 selected for removal")
    tab2.locator("#members .sel-cb").nth(1 - selected_index).click()
    expect(tab2.locator("#members .sel-cb:checked")).to_have_count(1)
    expect(tab2.locator("#groupSelectionSummary")).to_have_text("1 of 2 selected for removal")

    # Confirming with the stale token is refused; the client re-previews and
    # re-opens the sheet with re-verified numbers instead of moving anything.
    page.bring_to_front()
    page.locator("#modalConfirm").click()
    expect(page.locator("#toastMessage")).to_contain_text(
        "selection changed since the preview"
    )
    page.locator("#modalBackdrop").wait_for(state="visible")
    expect(page.locator("#modalTitle")).to_have_text("Delete all selected exact matches?")
    expect(page.locator("#modalBody .preview-notice")).to_contain_text("re-verified")
    assert sorted(path.name for path in duplicate_images.iterdir()) == [
        "duplicate.png",
        "keeper.png",
    ]
    page.locator("#modalCancel").click()
    page.locator("#modalBackdrop").wait_for(state="hidden")
    assert tab2_errors == []
    assert page_errors == []


@pytest.mark.e2e
def test_escape_discards_preview_and_reopening_renews_the_token(
    page, live_dedupe_server: str, duplicate_images: Path
) -> None:
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.locator("#paths").fill(str(duplicate_images))
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)
    page.locator(".group-item").first.click()
    page.locator("#members .card").first.wait_for(state="visible")
    page.locator("#toast").wait_for(state="hidden", timeout=10_000)

    # Escape closes the sheet without moving anything; the preview dies with it.
    page.locator("#btnTrashExact").click()
    page.locator("#modalBackdrop").wait_for(state="visible")
    assert "preview valid for" in page.locator("#modalValidity").inner_text()
    page.keyboard.press("Escape")
    page.locator("#modalBackdrop").wait_for(state="hidden")
    assert sorted(path.name for path in duplicate_images.iterdir()) == [
        "duplicate.png",
        "keeper.png",
    ]

    # Reopening runs a fresh preview: the server-issued validity line is back.
    page.locator("#btnTrashExact").click()
    page.locator("#modalBackdrop").wait_for(state="visible")
    assert "preview valid for" in page.locator("#modalValidity").inner_text()
    page.locator("#modalCancel").click()
    page.locator("#modalBackdrop").wait_for(state="hidden")
    assert sorted(path.name for path in duplicate_images.iterdir()) == [
        "duplicate.png",
        "keeper.png",
    ]
    assert page_errors == []


@pytest.mark.e2e
def test_parallel_streams_toggle_controls_cross_folder_groups(
    page, live_dedupe_server: str, tmp_path: Path
) -> None:
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    folder_a = tmp_path / "a"
    folder_b = tmp_path / "b"
    folder_a.mkdir()
    folder_b.mkdir()
    Image.new("RGB", (48, 32), (25, 100, 180)).save(folder_a / "same.png")
    shutil.copyfile(folder_a / "same.png", folder_b / "same.png")

    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.locator("#paths").fill(f"{folder_a}, {folder_b}")
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)

    # The default finds copies that exist only across selected folders.
    expect(page.locator("#streamProgress")).to_be_hidden()
    expect(page.locator("#countExact")).to_have_text("1")
    expect(page.locator("#countAll")).not_to_have_text("0")
    page.locator('.tab[data-kind="exact"]').click()
    expect(page.locator(".group-item")).to_have_count(1)

    # Explicitly separate scans still keep each folder independent.
    page.locator("#scanCollapse").click()
    # Chip checkboxes are visually hidden behind their label; force the toggle.
    page.locator("#optParallel").check(force=True)
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)
    expect(page.locator("#streamProgress .stream-row")).to_have_count(2)
    expect(page.locator("#countExact")).to_have_text("0", timeout=20_000)
    assert page_errors == []


@pytest.mark.e2e
def test_launch_resets_folder_mode_but_preserves_other_preferences(
    page, live_dedupe_server: str
) -> None:
    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.evaluate("""() => localStorage.setItem('dedupe.scanSettings.v1', JSON.stringify({
        optParallel: true, threshold: '3', exclusions: '*.tmp', optVideos: false
    }))""")
    page.reload(wait_until="domcontentloaded")
    expect(page.locator("#optParallel")).not_to_be_checked()
    expect(page.locator("#threshold")).to_have_value("3")
    expect(page.locator("#exclusions")).to_have_value("*.tmp")
    expect(page.locator("#optVideos")).not_to_be_checked()

    page.locator("#optParallel").check(force=True)
    expect(page.locator("#scanPreset")).to_have_value("custom")
    page.reload(wait_until="domcontentloaded")
    expect(page.locator("#scanPreset")).to_have_value("cleanup")
    expect(page.locator("#optParallel")).not_to_be_checked()


@pytest.mark.e2e
def test_saved_review_is_offered_not_loaded_and_resume_reports_pruned_files(
    page, tmp_path: Path, duplicate_images: Path
) -> None:
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    session_path = tmp_path / "review.json"

    # Scan once through the UI; completion persists the durable review session.
    app = create_app(review_session_path=session_path)
    app.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hash-cache.sqlite3")
    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        page.locator("#paths").fill(str(duplicate_images))
        page.locator("#btnScan").click()
        page.locator("#actionBar").wait_for(state="visible", timeout=20_000)
        assert session_path.exists()

    # One scanned file changes on disk before the restart.
    Image.new("RGB", (64, 64), (200, 30, 30)).save(duplicate_images / "duplicate.png")

    # A new server starts clean: the banner offers the saved review instead of
    # loading it, and resuming revalidates against disk and reports the pruned
    # file with its reason.
    resumed = create_app(review_session_path=session_path)
    resumed.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hash-cache.sqlite3")
    with _serve_app(resumed) as url:
        page.goto(url, wait_until="domcontentloaded")
        # The page opens on the empty setup with the offer in the banner.
        expect(page.locator("#emptyState")).to_be_visible()
        expect(page.locator(".group-item")).to_have_count(0)
        expect(page.locator("#sessionStatus")).to_be_visible()
        expect(page.locator("#btnResumeSession")).to_be_visible()
        expect(page.locator("#sessionStatusText")).to_contain_text("Saved review from")

        page.locator("#btnResumeSession").click()
        expect(page.locator("#results")).to_be_visible()
        page.locator(".group-item").first.wait_for(state="attached")
        # The exact group lost a member below its two-file minimum.
        expect(page.locator("#countExact")).to_have_text("0")
        expect(page.locator("#countAll")).to_have_text("1")
        expect(page.locator("#sessionStatusText")).to_contain_text("Resumed review")
        expect(page.locator("#sessionStatusText")).to_contain_text("1 stale file pruned")
        expect(page.locator("#sessionPrunedSummary")).to_contain_text(
            "1 changed since the scan"
        )
        page.locator("#sessionPrunedSummary").click()
        expect(page.locator("#sessionPrunedList")).to_contain_text("duplicate.png")
        expect(page.locator("#sessionPrunedList")).to_contain_text("changed since scan")
        # Once resumed, the offer is spent: only discard remains in the banner.
        expect(page.locator("#btnResumeSession")).to_be_hidden()

        # Discard removes the durable state and returns to the empty setup.
        page.locator("#btnDiscardSession").click()
        page.locator("#modalBackdrop").wait_for(state="visible")
        expect(page.locator("#modalTitle")).to_have_text("Discard saved review?")
        page.locator("#modalConfirm").click()
        page.locator("#toast").filter(has_text="Saved review discarded").wait_for(
            state="visible"
        )
        assert not session_path.exists()
        expect(page.locator("#emptyState")).to_be_visible()
        expect(page.locator("#results")).to_be_hidden()
        expect(page.locator(".group-item")).to_have_count(0)
    assert page_errors == []


@pytest.mark.e2e
def test_selections_survive_a_server_restart(
    page, tmp_path: Path, duplicate_images: Path
) -> None:
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    session_path = tmp_path / "review.json"

    # Scan, then undo the suggested selection (1 selected -> 0 selected).
    app = create_app(review_session_path=session_path)
    app.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hash-cache.sqlite3")
    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        page.locator("#paths").fill(str(duplicate_images))
        page.locator("#btnScan").click()
        page.locator("#actionBar").wait_for(state="visible", timeout=20_000)
        page.locator('.tab[data-kind="exact"]').click()
        expect(page.locator(".group-item")).to_have_count(1)
        page.locator(".group-item").click()
        page.locator("#members .card").first.wait_for(state="visible")
        expect(page.locator("#members .sel-cb:checked")).to_have_count(1)
        page.locator("#members .card.selected .sel-cb").click()
        # The summary rewrites only after the selection POST (and its
        # synchronous session persist) has completed.
        expect(page.locator("#groupSelectionSummary")).to_have_text(
            "0 of 2 selected for removal"
        )

    # A new server starts clean; resuming restores groups and selections.
    resumed = create_app(review_session_path=session_path)
    resumed.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hash-cache.sqlite3")
    with _serve_app(resumed) as url:
        page.goto(url, wait_until="domcontentloaded")
        page.locator("#btnResumeSession").click()
        page.locator("#results").wait_for(state="visible", timeout=10_000)
        page.locator('.tab[data-kind="exact"]').click()
        expect(page.locator(".group-item")).to_have_count(1)
        page.locator(".group-item").click()
        page.locator("#members .card").first.wait_for(state="visible")
        expect(page.locator("#members .sel-cb:checked")).to_have_count(0)
        expect(page.locator("#members .card.selected")).to_have_count(0)
        expect(page.locator("#groupSelectionSummary")).to_have_text(
            "0 of 2 selected for removal"
        )
    assert page_errors == []


@pytest.mark.e2e
def test_sticky_toast_queues_newer_toasts(
    page, live_dedupe_server: str, duplicate_images: Path
) -> None:
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.locator("#paths").fill(str(duplicate_images))
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)
    page.locator(".group-item").first.click()
    page.locator("#members .card").first.wait_for(state="visible")
    page.locator("#toast").wait_for(state="hidden", timeout=10_000)

    # A sticky error toast stays until dismissed.
    selection_calls: list[str] = []

    def fail_selection(route) -> None:
        selection_calls.append(route.request.url)
        route.fulfill(status=500, content_type="application/json", body='{"error": "boom"}')

    page.route("**/api/selection", fail_selection)
    page.locator("#members .sel-cb").first.click()
    page.locator("#toast").filter(has_text="boom").wait_for(state="visible")

    # A repeat of the same failure collapses into the visible toast.
    page.locator("#members .sel-cb").nth(1).click()
    for _ in range(50):
        if len(selection_calls) >= 2:
            break
        page.wait_for_timeout(100)
    assert len(selection_calls) == 2
    expect(page.locator("#toastMessage")).to_have_text("boom")

    # A different failure queues behind the sticky toast, never replacing it.
    smart_select_calls: list[str] = []
    page.route(
        "**/api/smart-select",
        lambda route: (
            smart_select_calls.append(route.request.url),
            route.fulfill(status=500, content_type="application/json", body='{"error": "zap"}'),
        ),
    )
    # Move focus off the checkbox so the "u" shortcut is not treated as typing.
    page.locator("#detailTitle").click()
    page.keyboard.press("u")
    for _ in range(50):
        if smart_select_calls:
            break
        page.wait_for_timeout(100)
    assert smart_select_calls
    page.wait_for_timeout(200)  # the toast() call trails the failed response
    expect(page.locator("#toastMessage")).to_have_text("boom")

    # Dismissing the sticky toast reveals the queued one; the queue then drains
    # (the collapsed "boom" repeat does not resurface).
    page.locator("#toastDismiss").click()
    expect(page.locator("#toastMessage")).to_have_text("zap")
    page.locator("#toastDismiss").click()
    page.locator("#toast").wait_for(state="hidden")
    assert page_errors == []


@pytest.mark.e2e
def test_random_review_decision_mechanics(
    page, live_dedupe_server: str, duplicate_images: Path
) -> None:
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.locator("#optRandomReview").check(force=True)
    page.locator("#paths").fill(str(duplicate_images))
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)

    page.locator('.tab[data-kind="random_review"]').click()
    expect(page.locator(".group-item")).to_have_count(1)
    page.locator(".group-item").click()
    page.locator("#members .decision-card").wait_for(state="visible")
    assert page.locator("#members .decision-card").count() == 1

    # ← stages a Delete and steps to the next candidate…
    page.keyboard.press("ArrowLeft")
    expect(page.locator("#detailMeta")).to_contain_text("1 reviewed")
    assert "1 marked Delete" in page.locator("#detailMeta").inner_text()
    expect(page.locator("#memberPagination .member-page-summary")).to_have_text("2 of 2")

    # …→ keeps it, and the drained pile enables the shared review action.
    page.keyboard.press("ArrowRight")
    expect(page.locator("#detailMeta")).to_contain_text("2 reviewed")
    assert "1 marked Delete" in page.locator("#detailMeta").inner_text()
    assert "0 remaining" in page.locator("#detailMeta").inner_text()
    expect(page.locator("#btnTrashReview")).to_be_enabled()
    page.locator("#toast").filter(has_text="Review complete").wait_for(state="visible")
    assert page_errors == []


@pytest.mark.e2e
def test_scan_streams_groups_and_cancel_restores_previous(
    page, live_dedupe_server: str, duplicate_images: Path, tmp_path: Path, monkeypatch
) -> None:
    import os
    import time

    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    # Baseline scan completes fully; its results are what Cancel must restore.
    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.locator("#paths").fill(str(duplicate_images))
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)
    page.locator("#toast").filter(has_text="Done").wait_for(state="visible")
    page.locator("#toast").wait_for(state="hidden", timeout=10_000)
    expect(page.locator("#countExact")).to_have_text("1")

    # A bigger fixture: exact-duplicate pairs of random-noise PNGs, so groups
    # keep streaming in while the similar-image stage is still hashing.
    big = tmp_path / "big"
    big.mkdir()
    for index in range(125):
        image_path = big / f"noise-{index:03d}-a.png"
        Image.frombytes("RGB", (96, 96), os.urandom(96 * 96 * 3)).save(image_path)
        shutil.copyfile(image_path, big / f"noise-{index:03d}-b.png")

    # Hold the similarity stage until the actual Cancel request arrives.
    # A fast machine can otherwise finish all 125 pairs between the browser
    # observing the first row and Playwright clicking the two controls.
    from dedupe import engine

    real_find = engine.find_similar_image_groups

    def wait_for_cancel(*args, **kwargs):
        deadline = time.monotonic() + 15
        while not kwargs["cancelled"]() and time.monotonic() < deadline:
            time.sleep(0.01)
        return real_find(*args, **kwargs)

    monkeypatch.setattr(engine, "find_similar_image_groups", wait_for_cancel)

    # Start the second scan from the collapsed setup bar.
    page.locator("#scanCollapse").click()
    page.locator("#paths").fill(str(big))
    page.locator("#btnScan").click()

    # Groups stream into the sidebar before the scan completes. One evaluate
    # per poll keeps the count and the scanning flag race-free.
    streamed = None
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        snapshot = page.evaluate(
            """() => ({
                groups: document.querySelectorAll(".group-item").length,
                scanning: !document.getElementById("btnCancelScan").hidden,
            })"""
        )
        if snapshot["groups"] > 0:
            streamed = snapshot
            break
        page.wait_for_timeout(100)
    assert streamed is not None, "no groups streamed into the sidebar within 30s"
    assert streamed["scanning"], "groups only appeared after the scan finished"

    # Cancel mid-run: the cancel control lives in the collapsed setup panel.
    # The "Cancelling…" toast is replaced almost immediately (the worker halts
    # between work items), faster than wait_for polls — observe the toast's
    # text transitions instead of waiting for a visible end state.
    page.evaluate(
        """() => {
          window.__toastLog = [];
          const el = document.getElementById("toastMessage");
          new MutationObserver(() => window.__toastLog.push(el.textContent))
            .observe(el, { childList: true, characterData: true, subtree: true });
        }"""
    )
    page.locator("#scanCollapse").click()
    page.locator("#btnCancelScan").click()
    # The scan stops and the previous (duplicate_images) results come back.
    expect(page.locator("#btnCancelScan")).to_be_hidden(timeout=30_000)
    expect(page.locator("#countExact")).to_have_text("1", timeout=30_000)
    expect(page.locator(".group-item")).to_have_count(2, timeout=30_000)
    toast_log = page.evaluate("window.__toastLog")
    assert any("Cancelling" in text for text in toast_log)
    assert page_errors == []


@pytest.mark.e2e
@pytest.mark.parametrize("kind", ["exact", "all_files", "random_review"])
@pytest.mark.parametrize("dimensions", [(400, 2400), (2400, 400)])
@pytest.mark.parametrize("media_type", ["image", "video"])
def test_card_media_stays_inside_preview(
    page, live_dedupe_server, tmp_path, kind, dimensions, media_type
):
    """Extreme aspect ratios cannot enlarge the grid track behind its clipped pane."""
    source = tmp_path / "edge.png"
    Image.new("RGB", dimensions, "gold").save(source)
    # The live status stream hides #results when there is no scan. This test
    # injects a card into an empty session, so keep a dummy summary visible
    # and stop the stream from racing the layout assertions.
    idle_status = (
        '{"scanning": false, "summary": {"group_count": 1, "exact_groups": 0,'
        ' "similar_groups": 0, "file_count": 1, "reclaimable_human": "0 B"}}'
    )
    page.route("**/api/thumbnail?*", lambda route: route.fulfill(path=source))
    page.route(
        "**/api/status",
        lambda route: route.fulfill(content_type="application/json", body=idle_status),
    )
    page.route(
        "**/api/events",
        lambda route: route.fulfill(content_type="text/event-stream", body=""),
    )
    page.set_viewport_size({"width": 1000, "height": 600})
    page.goto(live_dedupe_server)
    page.evaluate("""async ({kind, dimensions, media_type}) => {
        const {state} = await import('/static/state.js');
        const {renderMembers} = await import('/static/members.js');
        state.eventSource?.close();
        document.querySelector('#emptyState').hidden = true;
        document.querySelector('#results').hidden = false;
        document.querySelector('#detailBody').hidden = false;
        document.querySelector('#detailEmpty').hidden = true;
        renderMembers({id: 'fit-test', kind, members: [{
            path: '/fixture/edge.png', media_type, size: 100,
            width: dimensions[0], height: dimensions[1],
        }]});
    }""", {"kind": kind, "dimensions": dimensions, "media_type": media_type})
    wrap = page.locator("#members .thumb-wrap")
    expect(wrap).to_be_visible()
    image = page.locator("#members .thumb-image, #members video")
    if media_type == "image":
        page.wait_for_function("() => document.querySelector('#members .thumb-image').naturalWidth > 0")
    bounds = image.bounding_box()
    pane = wrap.bounding_box()
    assert bounds and pane
    assert bounds["width"] > 0 and bounds["height"] > 0
    # Chromium can round an absolutely positioned media edge by nearly three
    # CSS pixels when its parent starts at a fractional coordinate. The pane
    # clips that sub-pixel overflow; the media must still fill the pane.
    edge_tolerance = 3
    assert bounds["x"] >= pane["x"] - edge_tolerance
    assert bounds["y"] >= pane["y"] - edge_tolerance
    assert (
        bounds["x"] + bounds["width"]
        <= pane["x"] + pane["width"] + edge_tolerance
    )
    assert (
        bounds["y"] + bounds["height"]
        <= pane["y"] + pane["height"] + edge_tolerance
    )
    assert bounds["width"] == pytest.approx(pane["width"], abs=2)
    assert bounds["height"] == pytest.approx(pane["height"], abs=2)
    expect(image).to_have_css("object-fit", "contain")
    if kind == "all_files":
        assert pane["width"] == pytest.approx(pane["height"], abs=1)
    else:
        assert pane["height"] <= 600 * 0.58 + 1

    # Exact copy rows and Files cards play video on hover; other cards embed a player.
    if media_type == "video" and kind in ("exact", "all_files"):
        page.route("**/api/media?*", lambda route: route.abort())
        page.locator("#members .thumb-wrap").hover()
        expect(image).to_have_attribute("src", re.compile(r"/api/media"))
        page.mouse.move(0, 0)
        expect(image).not_to_have_attribute("src", re.compile(r".+"))
    elif media_type == "video":
        expect(image).to_have_attribute("controls", "")
        expect(image).to_have_attribute("src", re.compile(r"/api/media"))
    elif kind == "all_files":
        page.locator("#members .thumb-wrap").hover()
        expect(page.locator("#hoverPreview")).to_be_visible(timeout=5000)
        preview = page.locator("#hoverPreviewImage").bounding_box()
        assert preview and preview["x"] >= 0 and preview["y"] >= 0
        assert preview["x"] + preview["width"] <= 1000
        assert preview["y"] + preview["height"] <= 600


@pytest.fixture
def review_media(tmp_path):
    """Different shapes, times, sizes, and motion to expose ordering/preview bugs."""
    records = []
    for index, (name, dimensions) in enumerate([
        ("portrait.png", (180, 420)), ("landscape.png", (680, 240)),
        ("animated.gif", (320, 180)),
    ]):
        path = tmp_path / name
        image = Image.new("RGB", dimensions, (35 + index * 60, 100, 160))
        if name.endswith("gif"):
            image.save(path, save_all=True, append_images=[Image.new("RGB", dimensions, "gold")],
                       duration=150, loop=0)
        else:
            image.save(path)
        stat = path.stat()
        records.append(FileRecord(
            str(path), stat.st_size, stat.st_mtime, MediaType.GIF if index == 2 else MediaType.IMAGE,
            path.suffix, device=stat.st_dev, inode=stat.st_ino, mtime_ns=stat.st_mtime_ns,
            width=dimensions[0], height=dimensions[1], face_count=index,
        ))
    return records


@pytest.mark.e2e
@pytest.mark.parametrize("kind", [GroupKind.NO_HUMANS, GroupKind.FACES, GroupKind.ALL_FILES])
def test_focus_gallery_navigation_and_recovery(page, tmp_path, review_media, kind):
    records = review_media
    if kind == GroupKind.NO_HUMANS:
        for record in records:
            record.face_count = 0
            record.human_detection_status = "no_person_detected"
            record.human_detection_signature = human_detection_signature()
    group = ReviewGroup("focus-test", kind, MediaType.MIXED, records, root=str(tmp_path))
    app = create_app(ScanResult(roots=[str(tmp_path)], files=records, groups=[group]),
                     review_session_path=tmp_path / "review.json")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": 1440, "height": 900})
    with _serve_app(app) as url:
        page.goto(url)
        page.locator(f'.tab[data-kind="{kind.value}"]').click()
        page.locator("#members .card").first.wait_for()
        # Details are opt-in, while dimensions and faces stay immediately visible.
        expect(page.locator("#members .path").first).to_be_hidden()
        page.locator("#btnMediaDetails").click()
        expect(page.locator("#members .path").first).to_be_visible()
        page.locator("#btnMediaDetails").click()
        page.locator("#previewSize").fill("520")
        expect(page.locator("#members")).to_have_css("--tile-size", "520px")
        paths = page.locator("#members .card").evaluate_all("cards => cards.map(c => c.dataset.path)")
        page.locator("#btnFocusView").click()
        expect(page.locator("#members .card")).to_have_count(1)
        expect(page.locator("#members .card")).to_have_attribute("data-path", paths[0])
        page.locator("#memberPagination .member-next").click()
        expect(page.locator("#members .card")).to_have_attribute("data-path", paths[1])
        page.locator("#btnFocusView").focus()
        page.keyboard.press("ArrowRight")
        expect(page.locator("#members .card")).to_have_attribute("data-path", paths[2])
        expect(page.locator("#memberPagination .member-next")).to_be_disabled()
        # Navigation never silently marks something reviewed or selected.
        assert group.reviewed_paths == [] and group.selected_for_removal == []
        page.keyboard.press("ArrowLeft")
        expect(page.locator("#members .card")).to_have_attribute("data-path", paths[1])
        # In focus view the picture is still the one-click Trash.
        page.locator("#members .thumb-wrap").click()
        expect(page.locator("#toast")).to_contain_text("Moved")
        assert not Path(paths[1]).exists()
        expect(page.locator("#members .card")).to_have_attribute("data-path", paths[2])
        page.locator("#toastAction").click()
        expect(page.locator("#toast")).to_contain_text("restored")
        assert Path(paths[1]).exists()
        page.locator("#btnGalleryView").click()
        expect(page.locator("#members .card:not(.deleted)")).to_have_count(3)
        assert page.locator("#members .card").evaluate_all(
            "cards => cards.map(c => c.dataset.path)"
        ) == paths
        assert errors == []


@pytest.mark.e2e
@pytest.mark.parametrize("kind", [GroupKind.LOW_RESOLUTION, GroupKind.RANDOM_REVIEW])
def test_decisions_from_expanded_review_keep_stage_and_animate(page, tmp_path, review_media, kind):
    group = ReviewGroup("decision-test", kind, MediaType.MIXED, review_media)
    app = create_app(ScanResult(roots=[str(tmp_path)], files=review_media, groups=[group]),
                     review_session_path=tmp_path / "review.json")
    with _serve_app(app) as url:
        page.goto(url)
        page.locator(f'.tab[data-kind="{kind.value}"]').click()
        page.locator("#members .inspect-media").click()
        page.locator("#lbKeep").click()
        expect(page.locator("#lbMeta")).to_have_text(review_media[1].path)
        page.keyboard.press("ArrowLeft")
        expect(page.locator("#lbMeta")).to_have_text(review_media[2].path)
        expect(page.locator("#lbImage")).to_have_attribute("src", re.compile(r"/api/media\?"))
        expect(page.locator("#lbZoom")).to_be_hidden()
        assert group.reviewed_paths == [review_media[0].path, review_media[1].path]
        assert group.selected_for_removal == [review_media[1].path]
        assert all(Path(member.path).exists() for member in review_media)
        page.locator("#lbClose").click()
        expect(page.locator("#members .card")).to_have_attribute("data-path", review_media[2].path)
        expect(page.locator("#members .thumb-image")).to_have_attribute("src", re.compile(r"/api/media\?"))


@pytest.mark.e2e
def test_similar_native_video_controls_never_commit_a_swipe(page, tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg required for playback fixture")
    video = tmp_path / "first.mp4"
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
        "testsrc=size=320x180:rate=12", "-t", "3", "-pix_fmt", "yuv420p", str(video),
    ], check=True)
    other = tmp_path / "second.mp4"
    shutil.copyfile(video, other)
    records = []
    for path in [video, other]:
        stat = path.stat()
        records.append(FileRecord(str(path), stat.st_size, stat.st_mtime, MediaType.VIDEO,
                                  ".mp4", width=320, height=180))
    group = ReviewGroup("video-pair", GroupKind.SIMILAR, MediaType.VIDEO, records,
                        suggested_keep=str(video), selected_for_removal=[str(other)])
    app = create_app(ScanResult(roots=[str(tmp_path)], files=records, groups=[group]),
                     review_session_path=tmp_path / "review.json")
    page.set_viewport_size({"width": 1280, "height": 800})
    with _serve_app(app) as url:
        page.goto(url)
        page.locator('.tab[data-kind="similar"]').click()
        expect(page.locator("#members video[controls]")).to_have_count(2)
        candidate = page.locator(".swipe-top video")
        page.locator("#syncVideos").check()
        candidate.evaluate("v => { v.currentTime = 1; }")
        page.wait_for_function("() => Math.abs(document.querySelector('.swipe-keeper video').currentTime - 1) < 0.2")
        expect(page.locator("#comparisonMetadata")).to_contain_text("no audio track")
        # Playback promises can stay pending if the media node is detached.
        # Assert progress with Playwright's bounded wait instead of hanging.
        candidate.evaluate("v => { v.play().catch(() => {}); }")
        page.wait_for_function("() => document.querySelector('.swipe-top video').currentTime > 0.2")
        assert page.evaluate("""async () => {
            const video = document.querySelector('.swipe-top video');
            await (await import('/static/groups.js')).loadGroups();
            return video.isConnected && !video.paused && video.currentTime > 0;
        }""")
        candidate.focus()
        page.keyboard.press("ArrowLeft")
        page.keyboard.press("ArrowRight")
        page.keyboard.press("Delete")
        assert video.exists() and other.exists()
        assert len(group.members) == 2
        page.wait_for_function("""() => {
            const action = document.querySelector('#swipeSame').getBoundingClientRect();
            const footer = document.querySelector('#actionBar').getBoundingClientRect();
            return action.top > 0 && action.bottom < footer.top;
        }""")
        page.locator(".swipe-top .swipe-expand").click()
        expect(page.locator("#lbVideo")).to_be_visible()
        assert candidate.evaluate("v => v.paused")
        page.locator("#lbClose").click()
        candidate.evaluate("v => { v.play().catch(() => {}); }")
        page.wait_for_function("() => !document.querySelector('.swipe-top video').paused")
        page.locator('.tab[data-kind="faces"]').click()
        expect(page.locator("#detailBody")).to_be_hidden()
        assert candidate.evaluate("v => v.paused")


@pytest.mark.e2e
def test_date_sort_handles_large_inventory(page, live_dedupe_server: str) -> None:
    page.goto(live_dedupe_server)
    result = page.evaluate("""async () => {
      const {state} = await import('/static/state.js');
      const {applyResultControls} = await import('/static/groups.js');
      const members = Array.from({length: 150000}, (_, i) => ({mtime: i, path: `/p/${i}`}));
      state.allGroups = [
        {id: 'older', kind: 'all_files', members: [{mtime: 2}]},
        {id: 'newest', kind: 'all_files', members},
      ];
      document.querySelector('#resultSort').value = 'date';
      const start = performance.now();
      applyResultControls();
      return {ids: state.groups.map(g => g.id), elapsed: performance.now() - start};
    }""")
    assert result["ids"] == ["newest", "older"]


@pytest.mark.e2e
def test_streamed_group_replay_and_filtered_focus(page, live_dedupe_server: str) -> None:
    first = "visible-first"
    page.route(f"**/api/groups/{first}", lambda route: route.fulfill(json={
        "id": first, "kind": "exact", "media_type": "image", "member_count": 2,
        "members": [{"path": first + "-keep"}, {"path": first + "-copy"}],
        "suggested_keep": first + "-keep", "selected_for_removal": [first + "-copy"],
    }))
    page.goto(live_dedupe_server)
    result = page.evaluate("""async () => {
      const {state} = await import('/static/state.js');
      const {addStreamedGroup} = await import('/static/groups.js');
      const makeGroup = (id, size) => ({
        id, kind: 'exact', media_type: 'image', member_count: 2, reclaimable_bytes: size,
        members: [{path: id + '-keep'}, {path: id + '-copy'}], selected_for_removal: [id + '-copy'],
      });
      state.currentId = 'a';
      document.querySelector('#resultSort').value = 'reclaimable';
      const snapshot = async () => {
        await new Promise(requestAnimationFrame);
        return [
          state.allGroups.map(g => g.id),
          [...document.querySelectorAll('.group-item')].map(row => row.dataset.id),
          document.querySelector('#countExact').textContent,
        ];
      };
      state.allGroups = [makeGroup('a', 5)];
      addStreamedGroup(makeGroup('b', 10));
      addStreamedGroup(makeGroup('a', 20));
      const first = await snapshot();
      // A completed fetch installs a fresh discovery order for replayed ids.
      state.allGroups = [makeGroup('b', 10)];
      addStreamedGroup(makeGroup('a', 20));
      addStreamedGroup(makeGroup('b', 30));
      const second = await snapshot();
      state.currentId = null;
      document.querySelector('#detailEmpty').hidden = false;
      document.querySelector('#resultSearch').value = 'visible';
      addStreamedGroup(makeGroup('hidden', 50));
      await snapshot();
      const hiddenFocus = state.currentId;
      addStreamedGroup(makeGroup('visible-first', 15));
      addStreamedGroup(makeGroup('visible-later', 40));
      const filtered = await snapshot();
      return {batches: [first, second], hiddenFocus, shown: filtered[1], focus: state.currentId};
    }""")
    assert result["batches"] == [[["a", "b"], ["a", "b"], "2"], [["b", "a"], ["b", "a"], "2"]]
    assert result["hiddenFocus"] is None
    assert result["shown"] == ["visible-later", "visible-first"]
    assert result["focus"] == first
    expect(page.locator("#members .card").first).to_have_attribute("data-path", first + "-keep")


@pytest.mark.e2e
def test_sidebar_partial_window_shift_keeps_scroll_anchor(page, live_dedupe_server: str) -> None:
    page.goto(live_dedupe_server)
    offsets = page.evaluate("""async () => {
      const {state} = await import('/static/state.js');
      const {renderGroupList} = await import('/static/groups.js');
      state.allGroups = Array.from({length: 275}, (_, i) => ({
        id: `test-${i}`, kind: 'similar', media_type: 'image', member_count: 2,
        members: [], selected_for_removal: [], reclaimable_bytes: 275 - i,
      }));
      state.groupListLimit = 250;
      document.querySelector('#results').hidden = false;
      renderGroupList();
      const list = document.querySelector('#groupList');
      list.scrollTop = 7000;
      const anchor = () => document.querySelector('[data-id="test-100"]')
        .getBoundingClientRect().top - list.getBoundingClientRect().top;
      const beforeNode = list.querySelector('[data-id="test-100"]');
      const before = anchor();
      document.querySelector('.group-more').click();
      const afterDown = anchor();
      const start = state.groupListStart;
      document.querySelector('.group-earlier').click();
      return {before, afterDown, afterUp: anchor(), start,
        retained: beforeNode === list.querySelector('[data-id="test-100"]'),
        count: list.querySelectorAll('.group-item').length};
    }""")
    assert offsets["retained"]
    assert offsets["start"] == 25
    assert offsets["count"] == 250
    assert offsets["afterDown"] == pytest.approx(offsets["before"], abs=1)
    assert offsets["afterUp"] == pytest.approx(offsets["before"], abs=1)
    slider = page.get_by_role("slider", name="Groups scroll position", exact=True)
    slider.press("End")
    expect(page.locator("#groupListPosition .scroll-percent")).to_have_text("100%")
    expect(page.locator("#groupList .group-item").last).to_have_attribute("data-id", "test-274")
    slider.press("Home")
    expect(page.locator("#groupListPosition .scroll-percent")).to_have_text("0%")
    expect(page.locator("#groupList .group-item").first).to_have_attribute("data-id", "test-0")


@pytest.mark.e2e
@pytest.mark.parametrize("saved_sets_scan", [False, True])
def test_launch_quickly_finds_exact_and_resized_copies(
    page, live_dedupe_server, tmp_path, saved_sets_scan
):
    originals, exports = tmp_path / "originals", tmp_path / "exports"
    originals.mkdir()
    exports.mkdir()
    source = Image.open(Path(__file__).parent / "fixtures/astronaut.png").convert("RGB")
    source.save(originals / "original.png")
    shutil.copyfile(originals / "original.png", exports / "copy.png")
    source.resize((256, 256)).save(exports / "export.jpg", quality=90)
    page_errors = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    page.goto(live_dedupe_server)
    if saved_sets_scan:
        page.evaluate("""() => localStorage.setItem('dedupe.scanSettings.v1', JSON.stringify({
            folderScopeVersion: 2, optExact: false, optSimilar: false, optSemantic: true,
            optDecider: true, optCountFaces: true, optNoHumans: true, optLowResolution: true,
            optRandomReview: true, optParallel: true
        }))""")
        page.reload()
    expect(page.locator("#scanPreset")).to_have_value("cleanup")
    for selector in ("#optSemantic", "#optDecider", "#optCountFaces", "#optNoHumans",
                     "#optLowResolution", "#optRandomReview", "#optParallel"):
        expect(page.locator(selector)).not_to_be_checked()
    page.locator("#preferredFolders").fill(str(originals))
    page.locator("#paths").fill(f"{originals}, {exports}")
    with page.expect_request("**/api/scan") as request:
        page.locator("#btnScan").click()
    sent = request.value.post_data_json
    assert sent["preferred_folders"] == [str(originals)]
    assert sent["parallel_streams"] is False
    assert sent["exact"] is True and sent["similar"] is True
    for option in ("semantic", "decider", "find_no_humans", "count_faces", "find_low_resolution"):
        assert sent[option] is False
    assert sent["random_review_count"] == 0
    expect(page.locator("#countExact")).to_have_text("1", timeout=20000)
    expect(page.locator("#countSets")).to_have_text("0")
    page.locator('.tab[data-kind="similar"]').click()
    expect(page.locator(".group-item")).to_have_count(1, timeout=20000)
    expect(page.locator("#resultSort")).to_have_value("opportunity")
    expect(page.locator("#comparisonSummary")).to_contain_text("preferred folder")
    page.reload()
    expect(page.locator("#preferredFolders")).to_have_value(str(originals))
    assert (originals / "original.png").exists() and (exports / "export.jpg").exists()
    assert page_errors == []


@pytest.mark.e2e
def test_difference_zoom_and_local_review_export(page, tmp_path):
    page.add_init_script("localStorage.setItem('dedupe.reviewLabels.v1', '{\"bad\":true}')")
    paths = [tmp_path / "original.png", tmp_path / "copy.png"]
    source = Image.open(Path(__file__).parent / "fixtures/astronaut.png").convert("RGB")
    source.resize((2048, 2048)).save(paths[0])
    source.resize((1024, 1024)).save(paths[1])
    records = [FileRecord(str(p), p.stat().st_size, p.stat().st_mtime, MediaType.IMAGE,
                          ".png", width=2048 // (i + 1), height=2048 // (i + 1))
               for i, p in enumerate(paths)]
    group = ReviewGroup("compare-upgrades", GroupKind.SIMILAR, MediaType.IMAGE, records,
                        suggested_keep=str(paths[0]))
    app = create_app(ScanResult(roots=[str(tmp_path)], files=records, groups=[group]),
                     review_session_path=tmp_path / "review.json")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": 1440, "height": 900})
    with _serve_app(app) as url:
        page.goto(url)
        page.locator('.tab[data-kind="similar"]').click()
        page.locator('.swipe-top .swipe-expand').click()
        page.locator("#lbCompareMode").select_option("difference")
        expect(page.locator("#lbKeeperImage")).to_have_css("mix-blend-mode", "difference")
        page.locator("#lbZoom").click()
        expect(page.locator("#lbImage")).to_have_attribute("src", re.compile("variant=full"))
        expect(page.locator("#lbKeeperImage")).to_be_visible()
        expect(page.locator("#lbKeeperImage")).to_have_attribute("src", re.compile("variant=full"))
        page.wait_for_function("""() => {
            const a = document.querySelector('#lbImage').getBoundingClientRect();
            const b = document.querySelector('#lbKeeperImage').getBoundingClientRect();
            return a.width > 0 && Math.abs(a.width-b.width) < 2 && Math.abs(a.height-b.height) < 2;
        }""")
        page.screenshot(path="/tmp/dedupe-difference-desktop.png")
        page.locator("#lbClose").click()
        page.set_viewport_size({"width": 390, "height": 844})
        page.screenshot(path="/tmp/dedupe-cleanup-mobile.png")
        page.set_viewport_size({"width": 1440, "height": 900})
        page.locator("#swipeDiff").click()
        page.wait_for_function("() => JSON.parse(localStorage.getItem('dedupe.reviewLabels.v1') || '[]').length === 1")
        with page.expect_download() as download:
            page.locator("#exportReviewLabels").click()
        import json
        data = json.loads(Path(download.value.path()).read_text())
        assert data["pairs"][0]["similar"] is False
        assert data["review"]["pairs"] == 1
        assert all(p.exists() for p in paths)
        assert errors == []


def test_files_review_sorts_and_filters_by_people_likelihood(page, tmp_path: Path) -> None:
    """"Fewest people first" scores the open folder on demand, then sorts and filters it."""
    pytest.importorskip("cv2")
    from dedupe.scanner import inventory

    media = tmp_path / "media"
    media.mkdir()
    shutil.copy(Path(__file__).parent / "fixtures" / "astronaut.png", media / "a-astronaut.png")
    still_life = Image.new("RGB", (480, 360), (150, 190, 230))
    still_life.paste((150, 90, 40), (60, 220, 200, 330))
    still_life.save(media / "b-still-life.png")
    result = ScanResult(roots=[str(media)], files=inventory([media]), groups=[])
    app = create_app(result, review_session_path=tmp_path / "review.json")
    app.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hash-cache.sqlite3")

    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        page.locator("#results").wait_for(state="visible", timeout=10_000)
        page.get_by_role("tab", name="Files 2").click()
        page.locator(".group-item").first.click()
        page.locator("#members .triage-card").first.wait_for(state="visible")
        names = page.locator("#members .card .name")
        expect(names.first).to_have_text("a-astronaut.png")  # folder order
        expect(page.locator("#members .people-score")).to_have_count(0)

        page.locator("#memberSort").select_option("people-asc")
        expect(page.locator("#members .people-score")).to_have_count(2, timeout=30_000)
        expect(names.first).to_have_text("b-still-life.png")
        expect(page.locator("#members .card").first.locator(".people-score")).to_have_text(
            re.compile(r"People (<1|\d)%")
        )

        page.locator("#memberPeople").select_option("probably-none")
        expect(page.locator("#members .card")).to_have_count(1)
        expect(names.first).to_have_text("b-still-life.png")

        page.locator("#memberPeople").select_option("any")
        expect(page.locator("#members .card")).to_have_count(2)


@pytest.mark.e2e
def test_opening_another_folder_takes_over_people_scoring(page, tmp_path: Path, monkeypatch) -> None:
    """A folder opened while another is still being ranked is ranked right away."""
    from dedupe.people_score import people_score_signature
    from dedupe.scanner import inventory

    roots = []
    for folder in ("first", "second"):
        root = tmp_path / folder
        root.mkdir()
        for index in range(2):
            Image.new("RGB", (32, 32), "navy").save(root / f"{folder}-{index}.png")
        roots.append(root)
    release_first = threading.Event()
    calls = []

    def score(pending, *, progress, cancelled, require_coverage):
        folder = Path(pending[0].path).parent.name
        calls.append((folder, len(pending)))
        for index, record in enumerate(pending, 1):
            # The first folder scores one file, then stalls until released.
            while record.path.endswith("first-1.png") and not release_first.wait(0.02):
                if cancelled():
                    raise InterruptedError("scan cancelled")
            record.people_score = 0.01
            record.people_score_signature = people_score_signature()
            progress(index, len(pending))
        return pending

    monkeypatch.setattr("dedupe.web.app.people_scoring_available", lambda: (True, None))
    monkeypatch.setattr("dedupe.web.app.score_people", score)
    result = ScanResult(roots=[str(root) for root in roots], files=inventory(roots), groups=[])
    app = create_app(result, review_session_path=tmp_path / "review.json")
    app.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hash-cache.sqlite3")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        page.locator('.tab[data-kind="all_files"]').click()
        first = page.locator(".group-item", has_text="first")
        second = page.locator(".group-item", has_text="second")
        names = page.locator("#members .card .name")
        first.click()
        expect(names).to_have_text(["first-0.png", "first-1.png"])
        page.locator("#memberPeople").select_option("probably-none")
        expect(page.locator("#members .triage-empty")).to_have_text("Ranking by people likelihood…")

        second.click()
        expect(names).to_have_text(["second-0.png", "second-1.png"])

        # Going back resumes the interrupted folder with only its unranked file.
        first.click()
        expect(names).to_have_text(["first-0.png"])
        expect(page.locator("#memberPagination .member-page-summary")).to_have_text(
            "Ranking by people likelihood… 0/1"
        )
        release_first.set()
        expect(names).to_have_text(["first-0.png", "first-1.png"])
        assert calls == [("first", 2), ("second", 2), ("first", 1)]
        expect(page.locator("#toast")).to_be_hidden()
        assert errors == []


@pytest.mark.e2e
def test_non_person_coverage_ranks_files_without_changing_review_decisions(
    page, tmp_path: Path, monkeypatch
) -> None:
    from dedupe.people_score import non_person_coverage_signature, people_score_signature
    from dedupe.scanner import inventory

    media = tmp_path / "media"
    media.mkdir()
    coverage = {
        "a-unknown.png": None,
        "b-lower.png": 91.021,
        "c-higher.png": 91.024,
        "d-zero.png": 0.0,
    }
    for name in coverage:
        Image.new("RGB", (32, 32), "navy").save(media / name)
    records = inventory([media])
    for record in records:
        record.people_score = 0.25
        record.people_score_signature = people_score_signature()
        record.face_count = 0
        record.human_detection_status = "no_person_detected"
        record.human_detection_signature = human_detection_signature()
        if Path(record.path).name == "a-unknown.png":
            record.non_person_coverage = 100.0
            record.non_person_coverage_signature = "old model"
    groups = [
        ReviewGroup(kind.value, kind, MediaType.IMAGE, list(records), root=str(media))
        for kind in (GroupKind.FACES, GroupKind.NO_HUMANS)
    ]
    finish_scoring = threading.Event()
    scoring_calls = []

    def score(pending, *, progress, cancelled, require_coverage):
        scoring_calls.append(require_coverage)
        assert finish_scoring.wait(10)
        for index, record in enumerate(pending, 1):
            assert not cancelled()
            value = coverage[Path(record.path).name]
            if value is not None:
                record.non_person_coverage = value
                record.non_person_coverage_signature = non_person_coverage_signature()
            progress(index, len(pending))
        return pending

    monkeypatch.setattr("dedupe.web.app.people_scoring_available", lambda: (True, None))
    monkeypatch.setattr("dedupe.web.app.score_people", score)
    app = create_app(ScanResult(roots=[str(media)], files=records, groups=groups),
                     review_session_path=tmp_path / "review.json")
    app.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hash-cache.sqlite3")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        page.locator('.tab[data-kind="all_files"]').click()
        names = page.locator("#members .card .name")
        expect(names).to_have_text(list(coverage))
        progress = page.locator("#memberPagination .member-page-summary")
        sort = page.locator("#memberSort")
        with page.expect_request(
            lambda req: req.url.endswith("/api/people-scores") and req.method == "POST"
        ) as request:
            sort.select_option(label="Non-person coverage")
        assert request.value.post_data_json["metric"] == "non_person_coverage"
        expect(progress).to_contain_text("Ranking by non-person coverage")
        expect(page.locator("#members .non-person-coverage")).to_have_text(
            ["Non-person coverage: Unknown"] * 4
        )

        for kind in (GroupKind.FACES, GroupKind.NO_HUMANS):
            page.locator(f'.tab[data-kind="{kind.value}"]').click()
            expect(page.locator("#detailTitle")).to_contain_text(
                "Faces" if kind == GroupKind.FACES else "Non-Human"
            )
            expect(sort.locator("option", has_text="Non-person coverage")).to_have_count(1)
            expect(progress).not_to_contain_text("Ranking")

        page.locator('.tab[data-kind="all_files"]').click()
        expect(progress).to_contain_text("Ranking by non-person coverage")
        finish_scoring.set()
        expect(names).to_have_text(["c-higher.png", "b-lower.png", "d-zero.png", "a-unknown.png"])
        badges = page.locator("#members .non-person-coverage")
        expect(badges.first).to_be_visible()
        expect(badges).to_have_text([
            "Non-person coverage: 91%", "Non-person coverage: 91%",
            "Non-person coverage: 0%", "Non-person coverage: Unknown",
        ])
        expect(badges.first).to_have_attribute("title", re.compile(
            r"outside detected person boxes.*sampled video or animation frames.*Not exact segmentation"
        ))
        expect(progress).not_to_contain_text("Ranking")
        expect(page.locator("#members .card.selected, #members .card.deleted")).to_have_count(0)
        page.locator("#btnFocusView").click()
        expect(names).to_have_text(["c-higher.png"])
        expect(badges).to_be_visible()
        assert scoring_calls == [True]
        assert all(Path(record.path).exists() for record in records)
        assert all(not group.selected_for_removal and not group.reviewed_paths for group in groups)
        assert errors == []


@pytest.mark.e2e
def test_review_goal_scans_only_its_detector_and_opens_its_tab(
    page, live_dedupe_server: str, tmp_path: Path
) -> None:
    media = tmp_path / "framed"
    media.mkdir()
    canvas = Image.new("RGB", (320, 240), (0, 0, 0))
    canvas.paste(Image.effect_noise((320, 180), 60).convert("RGB"), (0, 30))
    canvas.save(media / "letterbox.png")
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    page.goto(live_dedupe_server, wait_until="domcontentloaded")

    page.locator("#scanPreset").select_option("crop")
    expect(page.locator("#presetHint")).to_contain_text("black bars")
    # The goal crops videos as well as images; its label and hint say so.
    expect(page.locator('#scanPreset option[value="crop"]')).to_contain_text("videos")
    expect(page.locator("#presetHint")).to_contain_text("videos")
    expect(page.locator("#optBlackBorders")).to_be_checked()
    for selector in ("#optExact", "#optSimilar", "#optCountFaces", "#optNoHumans",
                     "#optLowResolution", "#optRandomReview"):
        expect(page.locator(selector)).not_to_be_checked()

    # Any change afterwards makes it a custom scan; picking the goal again resets it.
    page.locator("#optLowResolution").check(force=True)
    expect(page.locator("#scanPreset")).to_have_value("custom")
    page.locator("#scanPreset").select_option("crop")
    expect(page.locator("#optLowResolution")).not_to_be_checked()

    page.locator("#paths").fill(str(media))
    with page.expect_request("**/api/scan") as request:
        page.locator("#btnScan").click()
    sent = request.value.post_data_json
    assert sent["find_black_borders"] is True
    assert sent["exact"] is False and sent["similar"] is False

    expect(page.locator(".tab.active")).to_have_attribute("data-kind", "crop")
    expect(page.locator("#members .crop-card")).to_have_count(1, timeout=20_000)
    page.locator("#toast").filter(has_text="Done — 1 to crop").wait_for(state="visible")
    assert page_errors == []


@pytest.mark.e2e
def test_cropping_keeps_the_crop_grid_still(page, live_dedupe_server: str, tmp_path: Path) -> None:
    """Applying or undoing a crop must not resize the picture, reload the
    other cards, or scroll the page."""
    media = tmp_path / "framed"
    media.mkdir()
    for index in range(12):
        width, height = (640, 480) if index % 2 else (480, 640)
        bar = 40 + 8 * index
        canvas = Image.new("RGB", (width, height), (0, 0, 0))
        noise = Image.effect_noise((width, height - 2 * bar), 60).convert("RGB")
        canvas.paste(noise, (0, bar))
        canvas.save(media / f"img{index:02d}.png")
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    page.set_viewport_size({"width": 1280, "height": 800})
    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.locator("#scanPreset").select_option("crop")
    page.locator("#paths").fill(str(media))
    page.locator("#btnScan").click()
    cards = page.locator("#members .crop-card")
    expect(cards).to_have_count(12, timeout=20_000)
    # Measure at the actual click position; otherwise Playwright may first
    # scroll the target into view, which isn't a jump caused by cropping.
    apply = cards.nth(4).locator(".crop-apply")
    apply.scroll_into_view_if_needed()
    expect(apply).to_be_in_viewport()

    measure = """() => {
      const main = document.querySelector('main');
      const cards = [...document.querySelectorAll('#members .crop-card')];
      const card = cards[4];
      const frame = card.querySelector('.crop-frame').getBoundingClientRect();
      const image = card.querySelector('.crop-image').getBoundingClientRect();
      return {
        scroll: main.scrollTop,
        frame: [frame.width, frame.height].map(Math.round),
        image: [image.left - frame.left, image.top - frame.top, image.width, image.height]
          .map(Math.round),
        heights: cards.map((c) => Math.round(c.getBoundingClientRect().height)),
        untouched: cards.filter((c, i) => i !== 4)
          .every((c) => c.querySelector('.crop-image').dataset.probe === 'kept'),
      };
    }"""
    page.evaluate("""() => document.querySelectorAll('#members .crop-image')
        .forEach((img) => { img.dataset.probe = 'kept'; })""")
    before = page.evaluate(measure)
    assert before["scroll"] > 0

    apply.click()
    expect(cards.nth(4)).to_have_class(re.compile(r"\bcropped\b"))
    page.wait_for_timeout(300)
    cropped = page.evaluate(measure)
    assert cropped["scroll"] == before["scroll"]
    assert cropped["frame"] == before["frame"]
    assert cropped["heights"] == before["heights"]
    assert cropped["untouched"]
    # The cropped picture sits inside the frame where the crop box was.
    left, top, width, height = cropped["image"]
    assert left == 0 and top > 0 and width == before["frame"][0]
    assert height < before["frame"][1]

    cards.nth(4).locator(".crop-undo").click()
    expect(cards.nth(4)).to_have_class(re.compile(r"\bpending\b"))
    page.wait_for_timeout(300)
    undone = page.evaluate(measure)
    assert undone["scroll"] == before["scroll"]
    assert undone["frame"] == before["frame"]
    assert undone["image"] == [0, 0, *before["frame"]]
    assert undone["untouched"]
    assert page_errors == []


@pytest.mark.e2e
def test_skipped_crop_reason_is_logged(page, live_dedupe_server: str, tmp_path: Path) -> None:
    """A skip lands in one click; the optional reason picked afterwards is
    recorded with the rejected suggestion in the decision log."""
    media = tmp_path / "framed"
    media.mkdir()
    for index in range(2):
        canvas = Image.new("RGB", (640, 480), (0, 0, 0))
        canvas.paste(Image.effect_noise((640, 400), 60).convert("RGB"), (0, 40))
        canvas.save(media / f"img{index}.png")
    page.goto(live_dedupe_server, wait_until="domcontentloaded")
    page.locator("#scanPreset").select_option("crop")
    page.locator("#paths").fill(str(media))
    page.locator("#btnScan").click()
    cards = page.locator("#members .crop-card")
    expect(cards).to_have_count(2, timeout=20_000)

    cards.nth(0).locator(".crop-skip").click()
    expect(cards.nth(0)).to_have_class(re.compile(r"\bskipped\b"))
    why = cards.nth(0).locator(".crop-skip-why")
    why.locator("summary").click()
    why.locator(".crop-skip-reason[data-reason='bars_intentional']").click()
    expect(cards.nth(0).locator(".crop-skip-why summary")).to_have_text(
        "Skipped: Bars are intentional"
    )
    note = cards.nth(0).locator(".crop-skip-note")
    note.fill("director's letterbox")
    note.press("Tab")

    log = tmp_path / "xdg-state" / "dedupe" / "decision-log.jsonl"
    page.wait_for_timeout(500)
    events = [json.loads(line) for line in log.read_text().splitlines()]
    assert [event["decision"] for event in events] == ["skipped", "annotated", "annotated"]
    assert events[0]["suggestion"]["top"] == 40
    assert events[1]["reason"] == "bars_intentional"
    assert events[2]["note"] == "director's letterbox"


@pytest.mark.e2e
def test_full_speed_embedding_is_a_remembered_look_alike_option(
    page, live_dedupe_server, tmp_path
):
    (tmp_path / "a.png").write_bytes(b"")
    page.goto(live_dedupe_server)
    page.evaluate("""() => localStorage.setItem('dedupe.scanSettings.v1', JSON.stringify({
        folderScopeVersion: 2, optSemanticFast: true
    }))""")
    page.reload()
    fast = page.locator("#optSemanticFast")
    expect(fast).to_be_checked()  # a speed preference, not reset by the launch preset
    assert page.locator("#semanticFields #optSemanticFast").count() == 1
    page.locator("#paths").fill(str(tmp_path))
    with page.expect_request("**/api/scan") as request:
        page.locator("#btnScan").click()
    sent = request.value.post_data_json
    assert sent["semantic"] is False and sent["semantic_full_speed"] is False


@pytest.mark.e2e
@pytest.mark.similar_board
def test_modern_ux_theme_dialogs_popovers_and_sidebar_geometry(
    page, live_dedupe_server: str, tmp_path: Path
) -> None:
    page_errors: list[str] = []
    console_errors: list[str] = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    page.on(
        "console",
        lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
    )

    media = tmp_path / "media"
    media.mkdir()
    base = Image.new("RGB", (64, 64), (25, 100, 180))
    base.save(media / "keeper.png")
    shutil.copyfile(media / "keeper.png", media / "exact_copy.png")
    similar = base.copy()
    similar.putpixel((0, 0), (26, 101, 181))
    similar.save(media / "similar_copy.png")

    page.set_viewport_size({"width": 1280, "height": 720})
    page.goto(live_dedupe_server, wait_until="domcontentloaded")

    # Theme switcher cycles Auto -> Light -> Dark -> Auto and persists choice.
    theme_btn = page.locator("#btnTheme")
    theme_label = page.locator("#themeLabel")
    expect(theme_label).to_have_text("Auto")
    theme_btn.click()
    expect(theme_label).to_have_text("Light")
    assert page.evaluate("document.documentElement.dataset.theme") == "light"
    assert page.evaluate("localStorage.getItem('dedupe.theme')") == "light"
    theme_btn.click()
    expect(theme_label).to_have_text("Dark")
    assert page.evaluate("document.documentElement.dataset.theme") == "dark"
    assert page.evaluate("localStorage.getItem('dedupe.theme')") == "dark"
    theme_btn.click()
    expect(theme_label).to_have_text("Auto")
    assert page.evaluate("document.documentElement.dataset.theme") is None
    assert page.evaluate("localStorage.getItem('dedupe.theme')") is None

    # Scan fixtures and verify sidebar #groupList is never crushed at 1280x720.
    page.locator("#paths").fill(str(media))
    page.locator("#btnScan").click()
    expect(page.locator("#results")).to_be_visible(timeout=20_000)
    expect(page.locator("#groupList .group-item").first).to_be_visible(timeout=20_000)
    group_list_box = page.locator("#groupList").bounding_box()
    assert group_list_box is not None
    assert group_list_box["height"] >= 180

    # History drawer opens as top-layer <dialog> and closes on Escape restoring focus.
    page.locator("#btnHistory").click()
    assert page.evaluate("document.getElementById('historyPanel').open") is True
    page.keyboard.press("Escape")
    assert page.evaluate("document.getElementById('historyPanel').open") is False
    assert page.evaluate("document.activeElement?.id") == "btnHistory"

    # Similar board renders interpolated keeper tooltip and light-dismiss guide popover.
    page.locator(".tab[data-kind='similar']").click()
    keeper_chip = page.locator(".board-chip.keeper").first
    expect(keeper_chip).to_be_visible(timeout=10_000)
    keeper_title = keeper_chip.get_attribute("title") or ""
    assert "${escapeHtml" not in keeper_title

    page.locator("#btnBoardGuide").click()
    assert page.evaluate("document.getElementById('boardGuidePopover').matches(':popover-open')")
    page.keyboard.press("Escape")
    assert (
        page.evaluate("document.getElementById('boardGuidePopover').matches(':popover-open')")
        is False
    )

    assert page_errors == []
    assert console_errors == []


@pytest.mark.e2e
def test_post_scan_setup_ergonomics_and_switching_scan_types(
    page, live_dedupe_server: str, tmp_path: Path
) -> None:
    page_errors: list[str] = []
    console_errors: list[str] = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    page.on(
        "console",
        lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
    )

    media = tmp_path / "media"
    media.mkdir()
    dup_a = media / "dup_a.png"
    Image.new("RGB", (64, 64), (25, 100, 180)).save(dup_a)
    shutil.copyfile(dup_a, media / "dup_b.png")
    letterbox = Image.new("RGB", (320, 240), (0, 0, 0))
    letterbox.paste(Image.effect_noise((320, 180), 60).convert("RGB"), (0, 30))
    letterbox.save(media / "letterbox.png")

    page.set_viewport_size({"width": 1280, "height": 720})
    page.goto(live_dedupe_server, wait_until="domcontentloaded")

    # Scan #1: default duplicate cleanup.
    page.locator("#paths").fill(str(media))
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)

    expect(page.locator("#scanPanel")).to_have_class("scan-panel collapsed")
    expect(page.locator("#scanCollapseGoal")).to_have_text("Duplicates")
    expect(page.locator("#scanCollapsePaths")).to_have_text(str(media))
    expect(page.locator("#progressBar")).to_be_hidden()

    # Expanding Scan setup post-scan gives a spacious scrollport, hides finished
    # progress bars, fits within the viewport, and supports Esc / Back to results.
    page.locator("#scanCollapse").click()
    expect(page.locator("#scanPanel")).to_have_class("scan-panel")
    expect(page.locator("#btnCollapseScan")).to_be_visible()
    expect(page.locator("#progressBar")).to_be_hidden()
    assert page.evaluate("document.getElementById('scanMain').clientHeight") >= 300
    assert page.evaluate("document.documentElement.scrollHeight <= innerHeight + 1")

    page.keyboard.press("Escape")
    expect(page.locator("#scanPanel")).to_have_class("scan-panel collapsed")
    assert page.evaluate("document.activeElement?.id") == "scanCollapse"

    page.locator("#scanCollapse").click()
    expect(page.locator("#btnCollapseScan")).to_be_visible()
    page.locator("#btnCollapseScan").click()
    expect(page.locator("#scanPanel")).to_have_class("scan-panel collapsed")

    # Scan #2: switch to Crop and tune a crop sub-option without clobbering Scan goal.
    page.locator("#scanCollapse").click()
    page.locator("#scanPreset").select_option("crop")
    page.locator("#optCropAggressiveness").select_option("aggressive")
    expect(page.locator("#scanPreset")).to_have_value("crop")
    page.locator("#btnScan").click()

    expect(page.locator(".tab.active")).to_have_attribute("data-kind", "crop")
    expect(page.locator("#scanCollapseGoal")).to_have_text("Crops")
    expect(page.locator("#members .crop-card")).to_have_count(1, timeout=20_000)

    # Scan #3: switch back to duplicate cleanup from Crop tab -> routes off Crop to All.
    page.locator("#scanCollapse").click()
    page.locator("#scanPreset").select_option("cleanup")
    page.locator("#btnScan").click()
    page.locator("#actionBar").wait_for(state="visible", timeout=20_000)

    expect(page.locator(".tab.active")).to_have_attribute("data-kind", "all")
    expect(page.locator("#scanCollapseGoal")).to_have_text("Duplicates")
    expect(page.locator("#countExact")).to_have_text("1", timeout=20_000)

    assert page_errors == []
    assert console_errors == []


@pytest.mark.e2e
def test_triage_delete_cursor_targets_and_non_delete_controls(
    page, tmp_path: Path
) -> None:
    """Custom SVG delete cursor applies strictly to delete targets on photos & videos."""
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg is required for the video fixture")

    media = tmp_path / "media"
    media.mkdir()
    photo = media / "a_sample.png"
    Image.new("RGB", (320, 240), (42, 104, 168)).save(photo)
    video = media / "b_clip.mp4"
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
            "-i", "testsrc=size=320x240:rate=12", "-t", "1", "-pix_fmt", "yuv420p",
            str(video),
        ],
        check=True,
    )
    records = []
    for path, mtype, ext in (
        (photo, MediaType.IMAGE, ".png"),
        (video, MediaType.VIDEO, ".mp4"),
    ):
        stat = path.stat()
        records.append(
            FileRecord(
                path=str(path),
                size=stat.st_size,
                mtime=stat.st_mtime,
                media_type=mtype,
                extension=ext,
                device=stat.st_dev,
                inode=stat.st_ino,
                mtime_ns=stat.st_mtime_ns,
                width=320,
                height=240,
            )
        )
    app = create_app(
        ScanResult(roots=[str(media)], files=records, groups=[]),
        review_session_path=tmp_path / "review.json",
    )
    app.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hash-cache.sqlite3")

    page.set_viewport_size({"width": 1440, "height": 900})
    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        page.locator("#results").wait_for(state="visible", timeout=10_000)
        page.locator(".group-item").first.click()
        page.locator("#members .triage-card").first.wait_for(state="visible")

        gallery_cursors = page.evaluate(
            """() => {
                const cards = [...document.querySelectorAll('#members .triage-card')];
                const photoCard = cards.find(c => !c.querySelector('video'));
                const videoCard = cards.find(c => !!c.querySelector('video'));
                const c = (el) => el ? getComputedStyle(el).cursor : null;
                return {
                    photoThumb: c(photoCard.querySelector('.thumb-wrap[data-click-trash]')),
                    videoThumb: c(videoCard.querySelector('.thumb-wrap[data-click-trash]')),
                    enlarge: c(photoCard.querySelector('.enlarge-candidate')),
                    reveal: c(photoCard.querySelector('.reveal')),
                };
            }"""
        )
        assert 'url("data:image/svg+xml,' in gallery_cursors["photoThumb"]
        assert 'url("data:image/svg+xml,' in gallery_cursors["videoThumb"]
        assert gallery_cursors["enlarge"] == "zoom-in"
        assert gallery_cursors["reveal"] == "pointer"

        # Trash photo and check deleted placeholder + Undo cursors.
        page.locator('#members .triage-card:not(:has(video)) .thumb-wrap').first.click()
        deleted_card = page.locator("#members .triage-card.deleted").first
        deleted_card.wait_for(state="visible")
        deleted_cursors = page.evaluate(
            """() => {
                const card = document.querySelector('#members .triage-card.deleted');
                return {
                    placeholder: getComputedStyle(card.querySelector('.deleted-preview')).cursor,
                    undo: getComputedStyle(card.querySelector('.undo-delete')).cursor,
                };
            }"""
        )
        assert deleted_cursors["placeholder"] == "default"
        assert deleted_cursors["undo"] == "pointer"
        deleted_card.locator(".undo-delete").click()
        expect(page.locator("#members .triage-card.deleted")).to_have_count(0)

        # Switch to Focus view: photo thumb still uses delete cursor, while
        # Focus video container is default and its Trash button uses delete cursor.
        page.locator("#btnFocusView").click()
        expect(page.locator("#members.focus-review")).to_be_visible()
        focus_photo_cursor = page.evaluate(
            "getComputedStyle(document.querySelector('#members .triage-card .thumb-wrap[data-click-trash]')).cursor"
        )
        assert 'url("data:image/svg+xml,' in focus_photo_cursor

        page.locator("#memberPagination .member-next").click()
        page.locator("#members .triage-card video.review-video").wait_for(state="visible")
        focus_video_cursors = page.evaluate(
            """() => {
                const card = document.querySelector('#members .triage-card');
                return {
                    videoWrap: getComputedStyle(card.querySelector('div.thumb-wrap')).cursor,
                    deleteBtn: getComputedStyle(card.querySelector('.delete-candidate')).cursor,
                };
            }"""
        )
        assert focus_video_cursors["videoWrap"] == "default"
        assert 'url("data:image/svg+xml,' in focus_video_cursors["deleteBtn"]


@pytest.mark.e2e
def test_all_files_rapid_click_mixed_photos_videos_and_hover_delete(
    page, tmp_path: Path
) -> None:
    """Rapid-clicking 6+ mixed photos & videos, unhovered overlay clicks, and
    hovered video clicks all delete reliably with zero 409s or /api/media 404s."""
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg is required for the video fixture")

    media = tmp_path / "media"
    media.mkdir()
    records: list[FileRecord] = []
    colors = [(42, 104, 168), (168, 72, 58), (54, 140, 92), (150, 112, 38)]
    sources = [
        "testsrc=size=320x240:rate=12",
        "smptebars=size=320x240:rate=12",
        "testsrc2=size=320x240:rate=12",
        "rgbtestsrc=size=320x240:rate=12",
    ]
    for i in range(4):
        p = media / f"item_{i * 2 + 1:02d}_photo.png"
        Image.new("RGB", (320, 240), colors[i]).save(p)
        st = p.stat()
        records.append(
            FileRecord(
                path=str(p), size=st.st_size, mtime=st.st_mtime,
                media_type=MediaType.IMAGE, extension=".png",
                device=st.st_dev, inode=st.st_ino, mtime_ns=st.st_mtime_ns,
                width=320, height=240,
            )
        )
        v = media / f"item_{i * 2 + 2:02d}_video.mp4"
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                "-i", sources[i], "-t", "1", "-pix_fmt", "yuv420p", str(v),
            ],
            check=True,
        )
        sv = v.stat()
        records.append(
            FileRecord(
                path=str(v), size=sv.st_size, mtime=sv.st_mtime,
                media_type=MediaType.VIDEO, extension=".mp4",
                device=sv.st_dev, inode=sv.st_ino, mtime_ns=sv.st_mtime_ns,
                width=320, height=240,
            )
        )

    app = create_app(
        ScanResult(roots=[str(media)], files=records, groups=[]),
        review_session_path=tmp_path / "review.json",
    )
    app.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hash-cache.sqlite3")

    page.set_viewport_size({"width": 1440, "height": 900})
    page_errors: list[str] = []
    console_errors: list[str] = []
    delete_statuses: list[int] = []
    media_404s: list[str] = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    page.on(
        "console",
        lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
    )
    page.on(
        "response",
        lambda resp: (
            delete_statuses.append(resp.status)
            if "/api/review-candidate/delete" in resp.url
            else media_404s.append(resp.url)
            if "/api/media" in resp.url and resp.status == 404
            else None
        ),
    )

    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        page.locator("#results").wait_for(state="visible", timeout=10_000)
        page.locator(".group-item").first.click()
        expect(page.locator("#members .triage-card")).to_have_count(8)

        # 1. Clicking over the hidden .card-actions region on an unhovered card
        #    must hit .thumb-wrap and trash the card rather than opening Lightbox.
        unhovered_pt = page.evaluate(
            """() => {
                const card = document.querySelectorAll('#members .triage-card')[2];
                const b1 = card.querySelector('.enlarge-candidate').getBoundingClientRect();
                const b2 = card.querySelector('.reveal').getBoundingClientRect();
                return {
                    x: (b1.right + b2.left) / 2,
                    y: (b1.top + b1.bottom) / 2,
                    path: card.dataset.path,
                };
            }"""
        )
        page.mouse.click(unhovered_pt["x"], unhovered_pt["y"])
        expect(
            page.locator(f'#members .triage-card.deleted[data-path="{unhovered_pt["path"]}"]')
        ).to_have_count(1)
        expect(page.locator("#lightbox")).to_be_hidden()

        # 2. Hover a video until inline hover preview plays, then click center to delete.
        hovered_video_card = page.locator("#members .triage-card:not(.deleted):has(video)").first
        hovered_video_path = hovered_video_card.get_attribute("data-path")
        hovered_wrap = hovered_video_card.locator(".thumb-wrap")
        hovered_wrap.hover()
        page.wait_for_function(
            """(p) => {
                const vid = document.querySelector(
                    `#members .triage-card[data-path=${JSON.stringify(p)}] video.hover-video`
                );
                return !!vid && (vid.getAttribute('src') || '').includes('/api/media') && !vid.paused;
            }""",
            arg=hovered_video_path,
            timeout=5_000,
        )
        vbox = hovered_wrap.bounding_box()
        assert vbox is not None
        page.mouse.click(vbox["x"] + vbox["width"] / 2, vbox["y"] + vbox["height"] / 2)
        expect(
            page.locator(f'#members .triage-card.deleted[data-path="{hovered_video_path}"]')
        ).to_have_count(1)

        # 3. Rapid-fire click all 6 remaining mixed photos & videos back-to-back.
        remaining_paths = page.evaluate(
            """() => {
                const wraps = [
                    ...document.querySelectorAll(
                        '#members .triage-card:not(.deleted) .thumb-wrap[data-click-trash]'
                    ),
                ];
                wraps.forEach((w) => w.click());
                return wraps.map((w) => w.dataset.path);
            }"""
        )
        assert len(remaining_paths) == 6
        expect(page.locator("#members .triage-card.deleted")).to_have_count(8, timeout=10_000)

        for rec in records:
            expect(
                page.locator(f'#members .triage-card.deleted[data-path="{rec.path}"]')
            ).to_be_visible()
        # Allow any trailing async response callbacks to finish.
        page.wait_for_timeout(400)

        assert len(delete_statuses) == 8
        assert all(status == 200 for status in delete_statuses)
        assert media_404s == []
        assert page_errors == []
        assert console_errors == []
        assert all(not Path(rec.path).exists() for rec in records)

        # 4. Undo restores cleanly (from per-card Undo and restores all fixtures).
        first_undo = page.locator("#members .undo-delete").first
        first_undo_path = first_undo.get_attribute("data-path")
        first_undo.click()
        expect(page.locator("#members .triage-card.deleted")).to_have_count(7, timeout=5_000)
        assert Path(first_undo_path).exists()

        while page.locator("#members .undo-delete").count() > 0:
            page.locator("#members .undo-delete").first.click()
            page.wait_for_timeout(80)
        expect(page.locator("#members .triage-card.deleted")).to_have_count(0, timeout=5_000)
        assert all(Path(rec.path).exists() for rec in records)


@pytest.mark.e2e
def test_triage_optimistic_delete_and_server_refusal_rollback(
    page, tmp_path: Path
) -> None:
    """Optimistic delete renders immediately before a delayed server reply and
    rolls back cleanly with an error toast when the server refuses."""
    media = tmp_path / "media"
    media.mkdir()
    p1 = media / "delayed.png"
    p2 = media / "refused.png"
    Image.new("RGB", (240, 180), (42, 104, 168)).save(p1)
    Image.new("RGB", (240, 180), (168, 72, 58)).save(p2)
    records = [
        FileRecord(
            path=str(p), size=p.stat().st_size, mtime=p.stat().st_mtime,
            media_type=MediaType.IMAGE, extension=".png",
            device=p.stat().st_dev, inode=p.stat().st_ino, mtime_ns=p.stat().st_mtime_ns,
            width=240, height=180,
        )
        for p in (p1, p2)
    ]
    app = create_app(
        ScanResult(roots=[str(media)], files=records, groups=[]),
        review_session_path=tmp_path / "review.json",
    )
    app.config["DEDUPE_CACHE_PATH"] = str(tmp_path / "hash-cache.sqlite3")

    gate = threading.Event()
    mode = {"refuse": False}

    def handle_delete(route):
        if mode["refuse"]:
            route.fulfill(
                status=400,
                content_type="application/json",
                body=json.dumps({
                    "error": "Kept in the Non-Human review — revise that decision before trashing it here"
                }),
            )
            return
        gate.wait(timeout=5)
        route.continue_()

    page.route("**/api/review-candidate/delete", handle_delete)

    with _serve_app(app) as url:
        page.goto(url, wait_until="domcontentloaded")
        page.locator("#results").wait_for(state="visible", timeout=10_000)
        page.locator(".group-item").first.click()
        expect(page.locator("#members .triage-card")).to_have_count(2)

        # Card 1 becomes .deleted immediately while server response is still blocked.
        page.locator(f'#members .triage-card[data-path="{p1}"] .thumb-wrap').click()
        expect(page.locator(f'#members .triage-card.deleted[data-path="{p1}"]')).to_be_visible(
            timeout=500
        )
        assert p1.exists()  # server has not completed yet

        gate.set()
        page.locator("#toast").filter(has_text="Moved delayed.png to Trash").wait_for()
        assert not p1.exists()

        # Card 2 is optimistically marked deleted, then rolled back with an error toast.
        mode["refuse"] = True
        page.locator(f'#members .triage-card[data-path="{p2}"] .thumb-wrap').click()
        page.locator("#toast.error").filter(has_text="Kept in the Non-Human review").wait_for(
            timeout=5_000
        )
        expect(page.locator(f'#members .triage-card.deleted[data-path="{p2}"]')).to_have_count(0)
        assert p2.exists()

        # Undo card 1 cleanly.
        page.locator(f'#members .triage-card[data-path="{p1}"] .undo-delete').click()
        expect(page.locator("#members .triage-card.deleted")).to_have_count(0, timeout=5_000)
        assert p1.exists()
