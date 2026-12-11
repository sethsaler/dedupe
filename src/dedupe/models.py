"""Core data models for scan inventory, groups, and results."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import asdict, dataclass, field, fields
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .human_policy import may_enter_no_person_review

if TYPE_CHECKING:
    from .borders import CropBox


class MediaType(str, Enum):
    IMAGE = "image"
    GIF = "gif"
    VIDEO = "video"
    MIXED = "mixed"
    OTHER = "other"


class GroupKind(str, Enum):
    EXACT = "exact"
    SIMILAR = "similar"
    NO_HUMANS = "no_humans"
    LOW_RESOLUTION = "low_resolution"
    RANDOM_REVIEW = "random_review"
    FACES = "faces"
    ALL_FILES = "all_files"
    SETS = "sets"
    CROP = "crop"


class ReviewPolicy(str, Enum):
    KEEP_ONE = "keep_one"
    INDEPENDENT_CANDIDATES = "independent_candidates"


class SmartRule(str, Enum):
    AUTOMATIC = "automatic"
    NEWEST = "newest"
    OLDEST = "oldest"
    LARGEST = "largest"
    SMALLEST = "smallest"
    SHORTEST_PATH = "shortest_path"
    DESELECT_ALL = "deselect_all"
    SELECT_CANDIDATES = "select_candidates"


IMAGE_EXTS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".heic",
    ".heif",
    ".webp",
    ".avif",
    ".tif",
    ".tiff",
    ".bmp",
    ".raw",
    ".cr2",
    ".nef",
    ".arw",
    ".dng",
}
GIF_EXTS = {".gif"}
VIDEO_EXTS = {
    ".mp4",
    ".mov",
    ".m4v",
    ".avi",
    ".mkv",
    ".webm",
    ".mts",
    ".m2ts",
    ".wmv",
    ".flv",
    ".3gp",
    ".mpg",
    ".mpeg",
    ".ts",
    ".vob",
}


def classify_media(path: Path) -> MediaType:
    ext = path.suffix.lower()
    if ext in GIF_EXTS:
        return MediaType.GIF
    if ext in IMAGE_EXTS:
        return MediaType.IMAGE
    if ext in VIDEO_EXTS:
        return MediaType.VIDEO
    return MediaType.OTHER


@dataclass
class FileRecord:
    path: str
    size: int
    mtime: float
    media_type: MediaType
    extension: str
    device: int | None = None
    inode: int | None = None
    mtime_ns: int | None = None
    width: int | None = None
    height: int | None = None
    sha256: str | None = None
    partial_hash: str | None = None
    phash: str | None = None
    dhash: str | None = None
    tile_phashes: str | None = None
    orientation_phashes: str | None = None
    video_fingerprint: str | None = None
    duration: float | None = None
    human_detection_status: str | None = None
    human_detector: str | None = None
    human_detection_signature: str | None = None
    human_frames_analyzed: int | None = None
    human_max_confidence: float | None = None
    face_count: int | None = None
    male_face_count: int | None = None
    female_face_count: int | None = None
    face_detector: str | None = None
    face_detection_signature: str | None = None
    # 0–1 "shows a person" likelihood for least-likely-first ordering.
    people_score: float | None = None
    people_score_signature: str | None = None
    # Suggested black-border crop "left,top,right,bottom,width,height" in
    # display orientation; "" when checked and clean, "dismissed" when the
    # user declined the suggestion. Valid only with the current signature.
    # This is the balanced-aggressiveness box; the conservative and
    # aggressive boxes measured in the same pass sit beside it, valid only
    # with the levels signature (None = not measured yet, "" = clean). A
    # dismissal in border_crop covers every level.
    border_crop: str | None = None
    border_signature: str | None = None
    border_crop_conservative: str | None = None
    border_crop_aggressive: str | None = None
    border_levels_signature: str | None = None
    error: str | None = None
    keeper_preference: int = 0
    capture_metadata: bool | None = None
    # Change time catches in-place edits that preserve both size and mtime.
    # Optional for older serialized review sessions and external callers.
    ctime_ns: int | None = None
    # Reference-library members can be compared but never removed or moved.
    protected: bool = False
    # Estimated percentage of the image not covered by people (0–100).
    non_person_coverage: float | None = None
    non_person_coverage_signature: str | None = None
    sharpness: float | None = None
    video_codec: str | None = None
    video_bitrate: int | None = None
    has_audio: bool | None = None
    video_flipped_fingerprint: list[str] | None = None
    video_informative: bool | None = None
    video_chroma: str | None = None

    @property
    def path_obj(self) -> Path:
        return Path(self.path)

    @property
    def pixels(self) -> int:
        if self.width and self.height:
            return self.width * self.height
        return 0

    @property
    def comparison_crop(self) -> CropBox | None:
        """Ignore obsolete detector results when ranking or comparing files.

        A legacy caller can supply an unsigned box directly. A versioned
        result must match the current detector, even with crop finding off.
        """
        if not self.border_crop:
            return None
        from .borders import BORDER_SIGNATURE, CropBox

        if self.border_signature not in (None, BORDER_SIGNATURE):
            return None
        return CropBox.decode(self.border_crop)

    @property
    def effective_pixels(self) -> int:
        """Usable content pixels excluding detected black borders or UI chrome."""
        raw_pixels = self.pixels
        box = self.comparison_crop
        if box is None:
            return raw_pixels
        cropped = box.crop_width * box.crop_height
        if raw_pixels > 0 and (box.width != self.width or box.height != self.height):
            return max(1, round(cropped * (raw_pixels / (box.width * box.height))))
        return cropped

    @property
    def mtime_sort_stamp(self) -> int:
        """Nanosecond modification stamp for newest-first ordering."""
        if self.mtime_ns is not None:
            return int(self.mtime_ns)
        return int(self.mtime * 1_000_000_000)

    def to_dict(self, *, compact: bool = False) -> dict[str, Any]:
        # Inventory records contain only immutable scalars. Avoid asdict's
        # recursive copying on every API response and review-session save.
        if compact:
            # Session readers default missing optional fields to None. Keep
            # meaningful zero, False and empty-string detector verdicts.
            d = {
                name: (list(value) if isinstance(value, list) else value)
                for name in _FILE_FIELD_NAMES
                if (value := getattr(self, name)) is not None or name not in _NULLABLE_FILE_FIELDS
            }
        else:
            d = {
                name: (list(value) if isinstance(value, list) else value)
                for name in _FILE_FIELD_NAMES
                for value in (getattr(self, name),)
            }
        d["media_type"] = self.media_type.value
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FileRecord:
        mt = data.get("media_type", "other")
        if isinstance(mt, str):
            mt = MediaType(mt)
        return cls(
            path=data["path"],
            size=int(data["size"]),
            mtime=float(data["mtime"]),
            media_type=mt,
            extension=(
                data["extension"] if "extension" in data else Path(data["path"]).suffix.lower()
            ),
            keeper_preference=int(data.get("keeper_preference", 0)),
            capture_metadata=data.get("capture_metadata"),
            device=data.get("device"),
            inode=data.get("inode"),
            mtime_ns=data.get("mtime_ns"),
            ctime_ns=data.get("ctime_ns"),
            protected=bool(data.get("protected", False)),
            width=data.get("width"),
            height=data.get("height"),
            sha256=data.get("sha256"),
            partial_hash=data.get("partial_hash"),
            phash=data.get("phash"),
            dhash=data.get("dhash"),
            tile_phashes=data.get("tile_phashes"),
            orientation_phashes=data.get("orientation_phashes"),
            video_fingerprint=data.get("video_fingerprint"),
            duration=data.get("duration"),
            human_detection_status=data.get("human_detection_status"),
            human_detector=data.get("human_detector"),
            human_detection_signature=data.get("human_detection_signature"),
            human_frames_analyzed=data.get("human_frames_analyzed"),
            human_max_confidence=data.get("human_max_confidence"),
            face_count=data.get("face_count"),
            male_face_count=data.get("male_face_count"),
            female_face_count=data.get("female_face_count"),
            face_detector=data.get("face_detector"),
            face_detection_signature=data.get("face_detection_signature"),
            people_score=data.get("people_score"),
            people_score_signature=data.get("people_score_signature"),
            non_person_coverage=data.get("non_person_coverage"),
            non_person_coverage_signature=data.get("non_person_coverage_signature"),
            sharpness=(
                float(data["sharpness"]) if data.get("sharpness") is not None else None
            ),
            video_codec=data.get("video_codec"),
            video_bitrate=(
                int(data["video_bitrate"]) if data.get("video_bitrate") is not None else None
            ),
            has_audio=(
                bool(data["has_audio"]) if data.get("has_audio") is not None else None
            ),
            video_flipped_fingerprint=(
                [str(item) for item in data["video_flipped_fingerprint"]]
                if isinstance(data.get("video_flipped_fingerprint"), (list, tuple))
                else None
            ),
            video_informative=(
                bool(data["video_informative"])
                if data.get("video_informative") is not None
                else None
            ),
            video_chroma=data.get("video_chroma"),
            border_crop=data.get("border_crop"),
            border_signature=data.get("border_signature"),
            border_crop_conservative=data.get("border_crop_conservative"),
            border_crop_aggressive=data.get("border_crop_aggressive"),
            border_levels_signature=data.get("border_levels_signature"),
            error=data.get("error"),
        )


_FILE_FIELD_NAMES = tuple(f.name for f in fields(FileRecord))
_NULLABLE_FILE_FIELDS = {f.name for f in fields(FileRecord) if f.default is None}


@dataclass
class ReviewGroup:
    id: str
    kind: GroupKind
    media_type: MediaType
    members: list[FileRecord]
    selected_for_removal: list[str] = field(default_factory=list)
    reviewed_paths: list[str] = field(default_factory=list)
    suggested_keep: str | None = None
    # Source scan root when folders are scanned as independent parallel streams.
    root: str | None = None
    # Members and anchors of pair-level *Mark as distinct* decisions. When the
    # group dissolves, every pair among the participants is recorded so the
    # reviewed files can never regroup — including member-vs-member pairs the
    # swipe UI never showed side by side.
    distinct_participants: list[str] = field(default_factory=list)
    # How a Similar group was matched: None for perceptual hashes, "semantic"
    # for EmbeddingGemma look-alikes. Semantic groups carry each non-keeper
    # member's cosine similarity with the keeper in match_scores.
    match_basis: str | None = None
    match_scores: dict[str, float] = field(default_factory=dict)
    match_details: dict[str, Any] = field(default_factory=dict)
    anchor_path: str | None = None
    reviewed: bool = False
    match_explanations: dict[str, str] = field(default_factory=dict)

    @property
    def requires_manual_review(self) -> bool:
        """These matches may differ outside the compared area, time or subject."""
        return self.match_basis in ("semantic", "video_version", "virtual_crop", "reference_removed")

    @property
    def policy(self) -> ReviewPolicy:
        if self.kind in (
            GroupKind.NO_HUMANS,
            GroupKind.LOW_RESOLUTION,
            GroupKind.RANDOM_REVIEW,
            GroupKind.FACES,
            GroupKind.ALL_FILES,
            GroupKind.SETS,
            GroupKind.CROP,
        ):
            return ReviewPolicy.INDEPENDENT_CANDIDATES
        return ReviewPolicy.KEEP_ONE

    @property
    def reclaimable_bytes(self) -> int:
        if not self.members:
            return 0
        if self.policy == ReviewPolicy.INDEPENDENT_CANDIDATES:
            selected = set(self.selected_for_removal)
            reviewed = set(self.reviewed_paths)
            return sum(
                m.size
                for m in self.members
                if m.path in selected
                and not m.protected
                and m.path in reviewed
                and (
                    self.kind != GroupKind.NO_HUMANS
                    or may_enter_no_person_review(m)
                )
            )
        keep = self.suggested_keep
        total = sum(m.size for m in self.members if not m.protected)
        if keep:
            keep_size = next((m.size for m in self.members if m.path == keep and not m.protected), 0)
            return max(0, total - keep_size)
        # keep largest as fallback
        return max(0, total - max(m.size for m in self.members))

    def to_dict(self, *, compact: bool = False) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind.value,
            "policy": self.policy.value,
            "media_type": self.media_type.value,
            "members": [m.to_dict(compact=compact) for m in self.members],
            "selected_for_removal": list(self.selected_for_removal),
            "reviewed_paths": list(self.reviewed_paths),
            "suggested_keep": self.suggested_keep,
            "reclaimable_bytes": self.reclaimable_bytes,
            "member_count": len(self.members),
            "root": self.root,
            "distinct_participants": list(self.distinct_participants),
            "match_basis": self.match_basis,
            "match_scores": dict(self.match_scores),
            "match_details": dict(self.match_details),
            "anchor_path": self.anchor_path,
            "reviewed": self.reviewed,
            "match_explanations": dict(self.match_explanations),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReviewGroup:
        kind = GroupKind(data["kind"])
        members = [FileRecord.from_dict(m) for m in data.get("members", [])]
        if kind == GroupKind.NO_HUMANS:
            # Loaded or hand-built results may be stale. A positive or missing
            # detector decision must never appear in the Non-Human review flow.
            # Keep newest-first order so Non-Human pages match a fresh scan.
            members = sorted(
                (
                    member
                    for member in members
                    if may_enter_no_person_review(member)
                ),
                key=lambda member: (-member.mtime_sort_stamp, member.path),
            )
        elif kind == GroupKind.FACES:
            # Cached results may predate a re-analysis. A member without a
            # current face count no longer belongs in the Faces review flow.
            members = sorted(
                (
                    member
                    for member in members
                    if member.face_count is not None and member.face_count >= 1
                ),
                key=lambda member: (
                    -member.face_count,
                    -member.mtime_sort_stamp,
                    member.path,
                ),
            )
        member_paths = {member.path for member in members}
        return cls(
            id=data["id"],
            kind=kind,
            media_type=MediaType(data["media_type"]),
            members=members,
            selected_for_removal=[
                path
                for path in data.get("selected_for_removal", [])
                if path in member_paths
            ],
            reviewed_paths=[
                path for path in data.get("reviewed_paths", []) if path in member_paths
            ],
            suggested_keep=data.get("suggested_keep"),
            root=data.get("root"),
            # Participants survive dismissed members: do not filter to
            # member_paths like the selection lists above.
            distinct_participants=list(data.get("distinct_participants", [])),
            match_basis=data.get("match_basis"),
            match_details=dict(data.get("match_details") or {}),
            match_scores={
                path: float(score)
                for path, score in (data.get("match_scores") or {}).items()
                if path in member_paths
            },
            anchor_path=data.get("anchor_path"),
            reviewed=bool(data.get("reviewed", False)),
            match_explanations={
                str(path): str(text)
                for path, text in (data.get("match_explanations") or {}).items()
                if path in member_paths
            },
        )


# Backward-compatible public name for existing JSON/CLI integrations.
DuplicateGroup = ReviewGroup


def effective_selected_paths(
    groups: list[DuplicateGroup],
    *,
    protection_groups: list[DuplicateGroup] | None = None,
) -> list[str]:
    """Return unique selections while retaining one member of every duplicate group."""
    # An explicit Keep decision in any independent review branch vetoes all
    # deletion suggestions for that path, including automatic duplicate picks.
    protection_source = protection_groups if protection_groups is not None else groups
    protected: set[str] = set()
    for group in protection_source:
        protected.update(member.path for member in group.members if member.protected)
        if group.policy == ReviewPolicy.INDEPENDENT_CANDIDATES and group.kind != GroupKind.CROP:
            # A crop decision (cropped or skipped) says nothing about keeping
            # the file, so only the other reviews' decisions protect it.
            protected.update(set(group.reviewed_paths) - set(group.selected_for_removal))
    ordered: list[str] = []
    selected: set[str] = set()
    for group in groups:
        if not group.selected_for_removal:
            continue
        members = {member.path: member for member in group.members}
        reviewed = (
            set(group.reviewed_paths)
            if group.policy == ReviewPolicy.INDEPENDENT_CANDIDATES else None
        )
        for path in group.selected_for_removal:
            if path in protected:
                continue
            if reviewed is not None and path not in reviewed:
                continue
            if (
                group.kind == GroupKind.NO_HUMANS
                and members.get(path)
                and not may_enter_no_person_review(members[path])
            ):
                continue
            if path in members and path not in selected:
                ordered.append(path)
                selected.add(path)

    for group in groups:
        if group.policy == ReviewPolicy.INDEPENDENT_CANDIDATES or not group.members:
            continue
        member_paths = {member.path for member in group.members}
        if member_paths <= selected:
            keep = group.suggested_keep
            if keep not in member_paths:
                keep = group.members[0].path
            selected.discard(keep)
    return [path for path in ordered if path in selected]


@dataclass
class ScanProgress:
    phase: str = "idle"
    files_found: int = 0
    files_processed: int = 0
    groups_found: int = 0
    bytes_scanned: int = 0
    message: str = ""
    done: bool = False
    error: str | None = None
    elapsed_seconds: float = 0.0
    eta_seconds: float | None = None
    # Set when this progress belongs to one folder's parallel scan stream.
    stream_index: int | None = None
    root: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class StageDiagnostics:
    """Bounded accounting for one scan stage (units are named explicitly)."""

    unit: str = "files"
    attempted: int = 0
    succeeded: int = 0
    failed: int = 0
    skipped: int = 0
    duration_seconds: float = 0.0
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StageDiagnostics:
        return cls(
            unit=str(data.get("unit", "files")),
            attempted=int(data.get("attempted", 0)),
            succeeded=int(data.get("succeeded", 0)),
            failed=int(data.get("failed", 0)),
            skipped=int(data.get("skipped", 0)),
            duration_seconds=float(data.get("duration_seconds", 0.0)),
            warnings=[str(value) for value in data.get("warnings", [])[:10]],
        )


@dataclass
class ScanDiagnostics:
    total_duration_seconds: float = 0.0
    cache_hits: int = 0
    stages: dict[str, StageDiagnostics] = field(default_factory=dict)
    first_duplicate_seconds: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_duration_seconds": self.total_duration_seconds,
            "first_duplicate_seconds": self.first_duplicate_seconds,
            "cache_hits": self.cache_hits,
            "stages": {name: stage.to_dict() for name, stage in self.stages.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ScanDiagnostics:
        raw_stages = data.get("stages", {})
        return cls(
            total_duration_seconds=float(data.get("total_duration_seconds", 0.0)),
            first_duplicate_seconds=data.get("first_duplicate_seconds"),
            cache_hits=int(data.get("cache_hits", 0)),
            stages={
                str(name): StageDiagnostics.from_dict(value)
                for name, value in raw_stages.items()
                if isinstance(value, dict)
            },
        )


@dataclass
class ScanResult:
    roots: list[str]
    files: list[FileRecord]
    groups: list[DuplicateGroup]
    exact_groups: int = 0
    similar_groups: int = 0
    no_human_files: int = 0
    low_resolution_files: int = 0
    random_review_files: int = 0
    faces_files: int = 0
    crop_files: int = 0
    reclaimable_bytes: int = 0
    errors: list[str] = field(default_factory=list)
    diagnostics: ScanDiagnostics = field(default_factory=ScanDiagnostics)
    protected_folders: list[str] = field(default_factory=list)
    job_id: str | None = None
    scan_settings: dict[str, Any] = field(default_factory=dict)

    def pending_crop_count(self, deleted_paths: Collection[str] = ()) -> int:
        pending = set()
        decided = set()
        for group in self.groups:
            if group.kind != GroupKind.CROP:
                continue
            reviewed = set(group.reviewed_paths)
            cropped = group.match_details.get("cropped") or {}
            for member in group.members:
                if member.path in reviewed or member.path in cropped:
                    decided.add(member.path)
                elif not member.protected and member.path not in deleted_paths:
                    pending.add(member.path)
        return len(pending - decided)

    def recompute_stats(self) -> None:
        self.exact_groups = sum(1 for g in self.groups if g.kind == GroupKind.EXACT)
        self.similar_groups = sum(1 for g in self.groups if g.kind == GroupKind.SIMILAR)
        self.no_human_files = sum(
            len(g.members) for g in self.groups if g.kind == GroupKind.NO_HUMANS
        )
        self.low_resolution_files = sum(
            len(g.members) for g in self.groups if g.kind == GroupKind.LOW_RESOLUTION
        )
        self.random_review_files = sum(
            len(g.members) for g in self.groups if g.kind == GroupKind.RANDOM_REVIEW
        )
        self.faces_files = sum(
            len(g.members) for g in self.groups if g.kind == GroupKind.FACES
        )
        self.crop_files = sum(
            len(g.members) for g in self.groups if g.kind == GroupKind.CROP
        )
        sizes = {member.path: member.size for group in self.groups for member in group.members}
        self.reclaimable_bytes = sum(
            sizes.get(path, 0) for path in effective_selected_paths(self.groups)
        )

    def to_dict(self, *, compact: bool = False) -> dict[str, Any]:
        self.recompute_stats()
        return {
            "roots": list(self.roots),
            "files": [f.to_dict(compact=compact) for f in self.files],
            "groups": [g.to_dict(compact=compact) for g in self.groups],
            "exact_groups": self.exact_groups,
            "similar_groups": self.similar_groups,
            "no_human_files": self.no_human_files,
            "low_resolution_files": self.low_resolution_files,
            "random_review_files": self.random_review_files,
            "faces_files": self.faces_files,
            "crop_files": self.crop_files,
            "reclaimable_bytes": self.reclaimable_bytes,
            "file_count": len(self.files),
            "group_count": len(self.groups),
            "errors": list(self.errors),
            "diagnostics": self.diagnostics.to_dict(),
            "protected_folders": list(self.protected_folders),
            "job_id": self.job_id,
            "scan_settings": dict(self.scan_settings),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ScanResult:
        groups = [DuplicateGroup.from_dict(g) for g in data.get("groups", [])]
        groups = [
            group
            for group in groups
            if group.members
            or group.kind not in (GroupKind.NO_HUMANS, GroupKind.FACES)
        ]
        result = cls(
            roots=list(data.get("roots", [])),
            files=[FileRecord.from_dict(f) for f in data.get("files", [])],
            groups=groups,
            errors=list(data.get("errors", [])),
            diagnostics=ScanDiagnostics.from_dict(data.get("diagnostics", {})),
            protected_folders=list(data.get("protected_folders", [])),
            job_id=data.get("job_id"),
            scan_settings=dict(data.get("scan_settings") or {}),
        )
        result.recompute_stats()
        return result
