"""Regression tests for merging monitor scans with saved review progress."""

from pathlib import Path

from dedupe.jobs import file_identity, merge_new_arrival_review
from dedupe.models import FileRecord, GroupKind, MediaType, ReviewGroup, ScanResult


def _record(
    path: str,
    inode: int,
    *,
    mtime: float = 1000.0,
    width=None,
    ctime_ns: int | None = None,
) -> FileRecord:
    return FileRecord(
        path=path,
        size=100,
        mtime=mtime,
        media_type=MediaType.IMAGE,
        extension=Path(path).suffix,
        device=1,
        inode=inode,
        mtime_ns=int(mtime * 1_000_000_000),
        ctime_ns=ctime_ns if ctime_ns is not None else int(mtime * 1_000_000_000),
        width=width,
    )


def _group(kind: GroupKind, members: list[FileRecord], **kwargs) -> ReviewGroup:
    return ReviewGroup(
        id=f"{kind.value}-test",
        kind=kind,
        media_type=MediaType.IMAGE,
        members=members,
        **kwargs,
    )


def _baseline(*records: FileRecord) -> dict:
    return {record.path: file_identity(record) for record in records}


def test_merge_preserves_saved_deselections_and_member_analysis() -> None:
    a = _record("/a.jpg", 1)
    b_old = _record("/b.jpg", 2, width=640)
    b_current = _record("/b.jpg", 2)
    c = _record("/c.jpg", 3)
    previous = ScanResult(
        roots=["/"], files=[a, b_old], groups=[
            _group(GroupKind.EXACT, [a, b_old], reviewed_paths=[b_old.path])
        ],
    )
    result = ScanResult(
        roots=["/"], files=[a, b_current, c], groups=[
            _group(GroupKind.EXACT, [a, b_current, c],
                   selected_for_removal=[b_current.path, c.path])
        ],
    )

    merge_new_arrival_review(result, previous, _baseline(a, b_old))

    (merged,) = [group for group in result.groups if group.kind == GroupKind.EXACT]
    assert {member.path for member in merged.members} == {a.path, b_current.path, c.path}
    assert merged.selected_for_removal == [c.path]
    assert next(member for member in merged.members if member.path == b_current.path).width == 640


def test_changed_file_does_not_join_its_old_and_new_exact_groups() -> None:
    x_old = _record("/x.jpg", 1, mtime=1000)
    x_new = _record("/x.jpg", 10, mtime=2000)
    y = _record("/y.jpg", 2)
    z = _record("/z.jpg", 3)
    previous = ScanResult(
        roots=["/"], files=[x_old, y], groups=[_group(GroupKind.EXACT, [x_old, y])]
    )
    result = ScanResult(
        roots=["/"], files=[x_new, y, z], groups=[_group(GroupKind.EXACT, [x_new, z])]
    )

    merge_new_arrival_review(result, previous, _baseline(x_old, y, z))

    exact = [group for group in result.groups if group.kind == GroupKind.EXACT]
    assert len(exact) == 1
    assert {member.path for member in exact[0].members} == {x_new.path, z.path}


def test_independent_merge_preserves_crop_adjustments_and_analysis() -> None:
    old = _record("/old.jpg", 1, width=1200)
    old.human_detection_status = "no_person"
    current_old_inventory = _record("/old.jpg", 1)
    arrival = _record("/arrival.jpg", 2)
    previous = ScanResult(
        roots=["/"], files=[old], groups=[
            _group(
                GroupKind.CROP,
                [old],
                match_details={"adjusted_crops": {old.path: "10,10,100,100,1200,800"}},
            )
        ],
    )
    result = ScanResult(
        roots=["/"], files=[current_old_inventory, arrival], groups=[
            _group(GroupKind.CROP, [arrival], match_details={"adjusted_crops": {}})
        ],
    )

    merge_new_arrival_review(result, previous, _baseline(old))

    (crop,) = [group for group in result.groups if group.kind == GroupKind.CROP]
    assert {member.path for member in crop.members} == {old.path, arrival.path}
    assert crop.match_details["adjusted_crops"][old.path] == "10,10,100,100,1200,800"
    carried = next(member for member in crop.members if member.path == old.path)
    assert carried.width == 1200
    assert carried.human_detection_status == "no_person"


def test_merge_preserves_unmarked_manual_deselection() -> None:
    keeper = _record("/z.jpg", 1)
    copy_old = _record("/a.jpg", 2)
    copy_current = _record("/a.jpg", 2)
    arrival = _record("/0.jpg", 3)
    previous = ScanResult(
        roots=["/"], files=[keeper, copy_old], groups=[
            # Automatic would select copy_old because keeper ranks first; the empty
            # saved selection is therefore itself the user's keep decision.
            _group(GroupKind.EXACT, [keeper, copy_old], selected_for_removal=[])
        ],
    )
    result = ScanResult(
        roots=["/"], files=[keeper, copy_current, arrival], groups=[
            _group(GroupKind.EXACT, [keeper, copy_current, arrival],
                   selected_for_removal=[copy_current.path, arrival.path])
        ],
    )

    merge_new_arrival_review(result, previous, _baseline(keeper, copy_old))

    (merged,) = [group for group in result.groups if group.kind == GroupKind.EXACT]
    assert merged.selected_for_removal == [arrival.path]


def test_new_full_frame_match_keeps_prior_crop_group_manual() -> None:
    a, b, c = [_record(f"/{i}.jpg", i) for i in range(3)]
    previous = ScanResult(
        roots=["/"], files=[a, b], groups=[
            _group(
                GroupKind.SIMILAR, [a, b], match_basis="virtual_crop",
                suggested_keep=a.path, selected_for_removal=[b.path],
            )
        ],
    )
    result = ScanResult(
        roots=["/"], files=[a, b, c], groups=[
            _group(GroupKind.SIMILAR, [a, c], suggested_keep=a.path, selected_for_removal=[c.path])
        ],
    )
    merge_new_arrival_review(result, previous, _baseline(a, b))
    (merged,) = result.groups
    assert merged.match_basis == "virtual_crop"
    assert merged.selected_for_removal == [b.path]


def test_replacement_does_not_inherit_crop_decision_or_adjustment() -> None:
    old = _record("/photo.jpg", 1, mtime=1000, width=1200)
    replacement = _record("/photo.jpg", 9, mtime=2000)
    crop_details = {
        "adjusted_crops": {old.path: "10,10,100,100,1200,800"},
        "chosen_crop_levels": {old.path: "aggressive"},
        "cropped": {old.path: {"original": "/trash/old.jpg"}},
        "skip_annotations": {old.path: {"reason": "keep"}},
        "restored_originals": _baseline(old),
    }
    previous = ScanResult(
        roots=["/"], files=[old], groups=[
            _group(
                GroupKind.CROP,
                [old],
                selected_for_removal=[old.path],
                reviewed_paths=[old.path],
                match_details=crop_details,
            )
        ],
    )
    result = ScanResult(
        roots=["/"], files=[replacement], groups=[
            _group(GroupKind.CROP, [replacement], match_details={"adjusted_crops": {}})
        ],
    )

    merge_new_arrival_review(result, previous, _baseline(old))

    (crop,) = [group for group in result.groups if group.kind == GroupKind.CROP]
    assert crop.selected_for_removal == []
    assert crop.reviewed_paths == []
    assert all(crop.match_details[key] == {} for key in crop_details)
    assert crop.members[0].width is None


def test_monitor_merge_resolves_conflicting_crop_cards_across_streams() -> None:
    prior = _record("/photos/inbox/prior.jpg", 1)
    arrival = _record("/photos/inbox/arrival.jpg", 2)
    roots = ["/photos", "/photos/inbox"]
    previous = ScanResult(roots=roots, files=[prior], groups=[
        _group(GroupKind.CROP, [prior], root=roots[0], reviewed_paths=[prior.path]),
        _group(GroupKind.CROP, [prior], root=roots[1]),
    ])
    result = ScanResult(roots=roots, files=[prior, arrival], groups=[
        _group(GroupKind.CROP, [arrival], root=roots[1]),
    ])
    merge_new_arrival_review(result, previous, _baseline(prior))
    (crop,) = result.groups
    assert crop.root == roots[1]
    assert {m.path for m in crop.members} == {prior.path, arrival.path}
    assert crop.reviewed_paths == [prior.path]
    assert result.pending_crop_count() == 1


def test_merge_keeps_undo_for_an_in_app_crop_and_forgets_removed_files() -> None:
    original = _record("/photo.jpg", 1)
    cropped = _record(original.path, 7)
    removed = _record("/removed.jpg", 3)
    entry = {"original": "/trash/original.jpg"}
    old_group = _group(
        GroupKind.CROP, [cropped, removed],
        reviewed_paths=[cropped.path, removed.path],
        match_details={"cropped": {
            cropped.path: entry,
            removed.path: {"original": "/trash/removed.jpg"},
        }},
    )
    previous = ScanResult(
        roots=["/"], files=[cropped, removed], groups=[old_group],
    )
    result = ScanResult(roots=["/"], files=[cropped, _record("/unbordered.jpg", 2)], groups=[])

    merge_new_arrival_review(result, previous, _baseline(original, removed))

    (group,) = result.groups
    assert [m.path for m in group.members] == [cropped.path]
    assert group.reviewed_paths == [cropped.path]
    assert group.match_details["cropped"] == {cropped.path: entry}


def test_undo_restored_crop_keeps_custom_adjustment() -> None:
    original = _record("/photo.jpg", 1, mtime=1000, width=1200)
    restored = _record("/photo.jpg", 22, mtime=2000, ctime_ns=2001, width=1200)
    identity = [
        restored.size,
        restored.mtime_sort_stamp,
        restored.ctime_ns,
        restored.device,
        restored.inode,
    ]
    previous = ScanResult(
        roots=["/"], files=[restored], groups=[
            _group(
                GroupKind.CROP,
                [restored],
                match_details={
                    "adjusted_crops": {restored.path: "10,10,100,100,1200,800"},
                    "restored_originals": {restored.path: identity},
                },
            )
        ],
    )
    fresh = _record("/photo.jpg", 22, mtime=2000, ctime_ns=2001)
    result = ScanResult(
        roots=["/"], files=[fresh], groups=[
            _group(GroupKind.CROP, [fresh], match_details={"adjusted_crops": {}})
        ],
    )

    merge_new_arrival_review(result, previous, _baseline(original))

    (crop,) = [group for group in result.groups if group.kind == GroupKind.CROP]
    assert crop.match_details["adjusted_crops"] == {
        restored.path: "10,10,100,100,1200,800"
    }


def test_independent_merge_keeps_a_saved_keep_decision_unselected() -> None:
    kept = _record("/kept.jpg", 1)
    pending = _record("/pending.jpg", 2)
    arrival = _record("/arrival.jpg", 3)
    previous = ScanResult(
        roots=["/"], files=[kept, pending], groups=[
            _group(GroupKind.LOW_RESOLUTION, [kept, pending], reviewed_paths=[kept.path])
        ],
    )
    result = ScanResult(
        roots=["/"], files=[kept, pending, arrival], groups=[
            _group(GroupKind.LOW_RESOLUTION, [kept, arrival],
                   selected_for_removal=[kept.path, arrival.path])
        ],
    )

    merge_new_arrival_review(result, previous, _baseline(kept, pending))

    (group,) = result.groups
    assert group.selected_for_removal == [arrival.path]
    assert kept.path in group.reviewed_paths
