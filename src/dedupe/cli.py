"""Command-line interface for dedupe."""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import shutil
import signal
import subprocess
import sys
import threading
from pathlib import Path

from . import __version__
from .models import GroupKind, SmartRule

# Parser constants mirrored from their owning modules so that --help and
# --version stay import-light; tests/test_cli.py pins them to the sources
# (human_detection.HUMAN_BACKENDS / DEFAULT_PHOTON_MODEL,
# semantic.DEFAULT_DUPLICATE_THRESHOLD).
HUMAN_BACKENDS = ("opencv", "photon", "ensemble")
DEFAULT_PHOTON_MODEL = "moondream3.1-9B-A2B"
SEMANTIC_DUPLICATE_THRESHOLD = 0.92


# Heavy scan/action entry points are imported lazily inside these delegates:
# every CLI invocation (even --help) previously paid for the engine, decider
# and human-detection import chains. Delegates keep the module-level names
# that tests monkeypatch (cli.run_scan, cli.apply_actions, ...).
def run_scan(*args, **kwargs):
    from .engine import run_scan as _run_scan

    return _run_scan(*args, **kwargs)


def run_scans_parallel(*args, **kwargs):
    from .engine import run_scans_parallel as _run_scans_parallel

    return _run_scans_parallel(*args, **kwargs)


def apply_actions(*args, **kwargs):
    from .actions import apply_actions as _apply_actions

    return _apply_actions(*args, **kwargs)


def isolate_groups(*args, **kwargs):
    from .actions import isolate_groups as _isolate_groups

    return _isolate_groups(*args, **kwargs)


def summarize_scan(*args, **kwargs):
    from .actions import summarize_scan as _summarize_scan

    return _summarize_scan(*args, **kwargs)


def undo_action(*args, **kwargs):
    from .actions import undo_action as _undo_action

    return _undo_action(*args, **kwargs)


def format_bytes(*args, **kwargs):
    from .actions import format_bytes as _format_bytes

    return _format_bytes(*args, **kwargs)


def decider_available(*args, **kwargs):
    from .decider import decider_available as _decider_available

    return _decider_available(*args, **kwargs)


def decider_url(*args, **kwargs):
    from .decider import decider_url as _decider_url

    return _decider_url(*args, **kwargs)


def apply_smart_select_all(*args, **kwargs):
    from .grouping import apply_smart_select_all as _apply_smart_select_all

    return _apply_smart_select_all(*args, **kwargs)


def application_version() -> str:
    """Return the installed distribution version, including in source checkouts."""
    import importlib.metadata

    try:
        return importlib.metadata.version("dedupe-media")
    except importlib.metadata.PackageNotFoundError:
        return __version__


class _VersionAction(argparse.Action):
    """Print the distribution version only when --version is actually used,
    so building the parser (every invocation) stays import-light."""

    def __init__(
        self,
        option_strings,
        dest=argparse.SUPPRESS,
        default=argparse.SUPPRESS,
        help=None,
    ):
        super().__init__(
            option_strings=option_strings, dest=dest, default=default, nargs=0, help=help
        )

    def __call__(self, parser, namespace, values, option_string=None):
        print(f"dedupe {application_version()}")
        parser.exit()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="dedupe",
        description=(
            "Find duplicate images, videos, and GIFs (Gemini-style). "
            "`dedupe PATH...` is a shortcut for `dedupe scan PATH...`."
        ),
    )
    p.add_argument(
        "--version", action=_VersionAction, help="show program's version number and exit"
    )
    sub = p.add_subparsers(dest="command", required=True)

    scan = sub.add_parser("scan", help="Scan folders for duplicates")
    scan.add_argument("--prefer-folder", action="append", default=[],
                      help="Prefer keeping files here (repeat in priority order)")
    scan.add_argument("--protect-folder", action="append", default=[],
                      help="Compare with this library but never remove or move its files")
    scan.add_argument("--video-versions", action="store_true",
                      help="Find video excerpts and soundtrack changes for manual review")
    scan.add_argument("paths", nargs="+", help="Folders or files to scan")
    scan.add_argument("--no-exact", action="store_true", help="Skip exact duplicate detection")
    scan.add_argument("--no-similar", action="store_true", help="Skip similar detection")
    scan.add_argument(
        "--find-no-person",
        "--find-no-humans",
        dest="find_no_humans",
        action="store_true",
        help="Surface non-human media: images/videos where OpenCV detects no person",
    )
    scan.add_argument(
        "--semantic",
        action="store_true",
        help=(
            "Group images by meaning with EmbeddingGemma 2: Sets of one subject, "
            "plus near-duplicates the hashes missed "
            "(needs DigUp: https://github.com/ARahim3/DigUp)"
        ),
    )
    scan.add_argument(
        "--semantic-threshold",
        type=float,
        default=0.88,
        metavar="COSINE",
        help="Cosine similarity for --semantic sets (default 0.88)",
    )
    scan.add_argument(
        "--semantic-duplicate-threshold",
        type=float,
        default=SEMANTIC_DUPLICATE_THRESHOLD,
        metavar="COSINE",
        help=(
            f"Cosine similarity for --semantic duplicates added to Similar "
            f"(default {SEMANTIC_DUPLICATE_THRESHOLD:.2f})"
        ),
    )
    scan.add_argument(
        "--semantic-full-speed",
        action="store_true",
        help=(
            "Embed new --semantic images at full GPU speed instead of macOS background "
            "priority: about a third less embedding time, but the Mac runs warmer"
        ),
    )
    scan.add_argument(
        "--decider",
        action="store_true",
        help=(
            "Judge --semantic duplicates OpenCV cannot confirm with Perplexity's Decider "
            "(implies --semantic; needs Decider.app running)"
        ),
    )
    scan.add_argument(
        "--count-faces",
        dest="count_faces",
        action="store_true",
        help="Count faces in images and GIFs with OpenCV (stored per file)",
    )
    scan.add_argument(
        "--find-black-borders",
        dest="find_black_borders",
        action="store_true",
        help=(
            "Find images and MP4/MOV videos framed by black bars, images framed in "
            "white or another flat colour, and screenshots with "
            "interface at the edges (status bar, app header, navigation bar, reply "
            "field), and suggest a crop (apply crops in `dedupe ui`, Crop tab)"
        ),
    )
    scan.add_argument(
        "--crop-aggressiveness",
        dest="crop_aggressiveness",
        choices=("conservative", "balanced", "aggressive"),
        default="balanced",
        metavar="LEVEL",
        help=(
            "How far --find-black-borders crop suggestions reach: conservative keeps "
            "only flat bars with a hard edge, balanced (default) also crops bars "
            "holding captions or noise, aggressive also takes dark-gray and hairline "
            "bars and colour bars holding a mark; every level keeps detected people whole. The level "
            "picks the candidates and is the Crop review's starting level per file"
        ),
    )
    scan.add_argument(
        "--no-low-resolution",
        action="store_true",
        help="Disable low-resolution review",
    )
    scan.add_argument(
        "--low-resolution-types",
        nargs="+",
        choices=("images", "gifs", "videos"),
        default=("images", "gifs", "videos"),
        metavar="TYPE",
        help="Media types for low-resolution review (default: images gifs videos)",
    )
    scan.add_argument(
        "--low-resolution-image-max-mp",
        type=float,
        default=1.0,
        metavar="MP",
        help="Flag images below this megapixel count (default: 1.0)",
    )
    scan.add_argument(
        "--low-resolution-gif-max-mp",
        type=float,
        default=1.0,
        metavar="MP",
        help="Flag GIFs below this megapixel count (default: 1.0)",
    )
    scan.add_argument(
        "--low-resolution-video-max-mp",
        type=float,
        default=1.0,
        metavar="MP",
        help="Flag videos below this megapixel count (default: 1.0)",
    )
    scan.add_argument(
        "--random-review-count",
        type=int,
        default=50,
        metavar="N",
        help="Random media files to review on each scan (default: 50; 0 disables)",
    )
    scan.add_argument(
        "--human-backend",
        choices=HUMAN_BACKENDS,
        default="opencv",
        help="Person detector: opencv (default), photon, or ensemble",
    )
    scan.add_argument(
        "--photon-model",
        default=DEFAULT_PHOTON_MODEL,
        metavar="MODEL",
        help=(
            f"Local Moondream model for Photon (default: {DEFAULT_PHOTON_MODEL}; "
            "first use downloads model weights)"
        ),
    )
    scan.add_argument("--no-images", action="store_true")
    scan.add_argument("--no-gifs", action="store_true")
    scan.add_argument("--no-videos", action="store_true")
    scan.add_argument("--hidden", action="store_true", help="Include hidden files")
    scan.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="GLOB",
        help="Exclude a file/folder name or root-relative glob (repeatable)",
    )
    scan.add_argument("--threshold", type=int, default=6, help="Image pHash Hamming threshold")
    scan.add_argument("--video-threshold", type=int, default=8, help="Video fingerprint threshold")
    scan.add_argument(
        "--workers",
        type=int,
        default=0,
        metavar="N",
        help=(
            "Parallel workers for hashing and OpenCV person detection "
            "(0 = auto, conservative; 1 = serial; stages have safety caps, and image "
            "hashing uses a higher N as given)"
        ),
    )
    scan.add_argument(
        "--parallel",
        action="store_true",
        help=(
            "Scan each folder as an independent, concurrent stream "
            "(no cross-folder dedup; groups only contain files from one folder)"
        ),
    )
    scan.add_argument(
        "--max-streams",
        type=int,
        default=0,
        metavar="N",
        help="Max folders to scan at once with --parallel (0 = auto)",
    )
    scan.add_argument(
        "--no-cache",
        action="store_true",
        help="Recompute hashes and person checks instead of reusing unchanged files",
    )
    scan.add_argument("--json", dest="json_out", metavar="FILE", help="Write results JSON")
    scan.add_argument(
        "--smart",
        choices=[r.value for r in SmartRule],
        default=SmartRule.AUTOMATIC.value,
    )
    scan.add_argument(
        "--action",
        choices=["none", "trash", "quarantine", "isolate"],
        default="none",
        help="Action after scan (default: report only). "
        "'isolate' copies each group into review folders for human inspection.",
    )
    scan.add_argument("--quarantine-dir", type=str, default=None)
    scan.add_argument(
        "--kinds",
        choices=["all", "duplicates", "exact", "similar"],
        default="all",
        help="Limit --action trash/quarantine to these group kinds (default: all). "
        "'exact' keeps one ranked copy per byte-identical group and removes the rest.",
    )
    scan.add_argument(
        "--review-dir",
        type=str,
        default=None,
        help="Destination root for --action isolate "
        "(default: <scanned source>/_Dedupe Review — always inside the source tree)",
    )
    scan.add_argument(
        "--isolate-mode",
        choices=["copy", "hardlink", "symlink", "move"],
        default="copy",
        help="How isolate places files (default: copy — originals stay put)",
    )
    scan.add_argument(
        "--isolate-kinds",
        choices=[
            "all",
            "exact",
            "similar",
            "no_humans",
            "low_resolution",
            "random_review",
        ],
        default="all",
        help="Which group kinds to isolate (default: all)",
    )
    scan.add_argument(
        "--allow-cross-device",
        action="store_true",
        help="Allow quarantine/isolate-move onto another volume "
        "(copies, verifies, then deletes the original instead of failing preflight)",
    )
    scan.add_argument("--dry-run", action="store_true", default=True)
    scan.add_argument("--execute", action="store_true", help="Actually perform --action")
    scan.add_argument("--ui", action="store_true", help="Open web UI after scan")
    scan.add_argument("--port", type=int, default=8765)

    ui = sub.add_parser("ui", help="Open the local web UI")
    ui.add_argument("--port", type=int, default=8765)
    ui.add_argument("--no-browser", action="store_true")
    ui.add_argument("--load", metavar="JSON", help="Load a previous scan result")

    # Standalone: isolate from a previous results JSON without re-scanning
    isolate = sub.add_parser(
        "isolate",
        help="Isolate groups from a previous --json scan into review folders",
    )
    isolate.add_argument("json_file", help="results.json from `dedupe scan --json`")
    isolate.add_argument(
        "--review-dir",
        type=str,
        default=None,
        help="Destination root for review folders "
        "(default: <scan root from JSON>/_Dedupe Review)",
    )

    isolate.add_argument(
        "--isolate-mode",
        choices=["copy", "hardlink", "symlink", "move"],
        default="copy",
    )
    isolate.add_argument(
        "--isolate-kinds",
        choices=[
            "all",
            "exact",
            "similar",
            "no_humans",
            "low_resolution",
            "random_review",
        ],
        default="all",
    )
    isolate.add_argument(
        "--allow-cross-device",
        action="store_true",
        help="Allow --isolate-mode move onto another volume (copy, verify, delete original)",
    )
    isolate.add_argument("--dry-run", action="store_true")
    isolate.add_argument(
        "--execute",
        action="store_true",
        help="Actually create folders (default is dry-run unless --execute)",
    )

    undo = sub.add_parser(
        "undo",
        help="Restore an executed trash or quarantine action from its JSON receipt",
    )
    undo.add_argument(
        "action_log",
        metavar="RECEIPT",
        help="Receipt id (see `dedupe receipts list`) or path to a receipt JSON",
    )
    undo.add_argument(
        "--execute",
        action="store_true",
        help="Actually restore files (default is a dry-run preview)",
    )
    undo.add_argument(
        "--log-dir",
        default=None,
        metavar="DIR",
        help="Receipt directory to resolve ids against (default: ~/.cache/dedupe/logs)",
    )

    receipts = sub.add_parser("receipts", help="List, inspect, and prune action receipts")
    receipts_sub = receipts.add_subparsers(dest="receipts_command", required=True)

    def _add_log_dir(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--log-dir",
            default=None,
            metavar="DIR",
            help="Receipt directory (default: ~/.cache/dedupe/logs)",
        )
        parser.add_argument("--json", action="store_true", help="Print machine-readable JSON")

    receipts_list = receipts_sub.add_parser("list", help="List receipts, newest first")
    receipts_list.add_argument("--limit", type=int, default=20, metavar="N")
    receipts_list.add_argument(
        "--no-previews", action="store_true", help="Hide dry-run preview receipts"
    )
    receipts_list.add_argument(
        "--undoable", action="store_true", help="Only receipts that can be undone"
    )
    _add_log_dir(receipts_list)

    receipts_show = receipts_sub.add_parser("show", help="Show one receipt")
    receipts_show.add_argument("receipt", metavar="ID", help="Receipt id, filename, or path")
    receipts_show.add_argument(
        "--items", type=int, default=20, metavar="N", help="Max items to print (0 = all)"
    )
    _add_log_dir(receipts_show)

    receipts_prune = receipts_sub.add_parser("prune", help="Delete old receipts")
    receipts_prune.add_argument(
        "--older-than", dest="older_than", type=float, metavar="DAYS",
        help="Delete receipts older than DAYS",
    )
    receipts_prune.add_argument(
        "--keep", type=int, metavar="N", help="Keep only the N newest receipts"
    )
    receipts_prune.add_argument(
        "--drop-previews", action="store_true", help="Delete every dry-run preview receipt"
    )
    receipts_prune.add_argument(
        "--execute", action="store_true", help="Actually delete (default is a preview)"
    )
    _add_log_dir(receipts_prune)

    benchmark = sub.add_parser(
        "benchmark-humans",
        help="Compare person detectors against a labeled JSON manifest",
    )
    benchmark.add_argument(
        "manifest",
        help="JSON list of {path, has_person}; relative paths use the manifest folder",
    )
    benchmark.add_argument(
        "--backends",
        nargs="+",
        choices=HUMAN_BACKENDS,
        default=["opencv"],
        help=(
            "Backends to compare (default: opencv). Selecting photon or ensemble "
            "may download model weights on first use."
        ),
    )
    benchmark.add_argument(
        "--photon-model",
        default=DEFAULT_PHOTON_MODEL,
        metavar="MODEL",
    )
    benchmark.add_argument(
        "--json",
        dest="json_out",
        metavar="FILE",
        help="Write detailed predictions and metrics as JSON",
    )

    rank_people = sub.add_parser(
        "rank-people",
        help="List media least likely to show people first (likeliest deletions first)",
    )
    rank_people.add_argument("paths", nargs="+", help="Files or folders to rank")
    rank_people.add_argument(
        "--limit", type=int, default=None, metavar="N", help="Print only the first N files"
    )
    rank_people.add_argument(
        "--max-score",
        type=float,
        default=None,
        metavar="SCORE",
        help="Only list files scoring at or below SCORE (0-1; e.g. 0.1)",
    )
    rank_people.add_argument("--workers", type=int, default=None, metavar="N")
    rank_people.add_argument("--include-hidden", action="store_true")
    rank_people.add_argument(
        "--no-cache", action="store_true", help="Neither read nor write the hash cache"
    )
    rank_people.add_argument("--json", action="store_true", help="Print machine-readable JSON")

    people_benchmark = sub.add_parser(
        "benchmark-people",
        help="Measure people-likelihood ranking against a labeled JSON manifest",
    )
    people_benchmark.add_argument(
        "manifest",
        help="JSON list of {path, has_person}; relative paths use the manifest folder",
    )
    people_benchmark.add_argument("--workers", type=int, default=None, metavar="N")
    people_benchmark.add_argument(
        "--json", dest="json_out", metavar="FILE", help="Write scores and metrics as JSON"
    )

    doctor = sub.add_parser("doctor", help="Check dependencies and writable application paths")
    doctor.add_argument("--json", action="store_true", help="Print machine-readable JSON")

    similarity = sub.add_parser(
        "benchmark-similarity",
        help="Evaluate similarity detection against a labeled pair manifest",
    )
    similarity.add_argument("manifest", help="JSON list of labeled media pairs")
    similarity.add_argument("--json", dest="json_out", required=True, metavar="OUTPUT")
    similarity.add_argument("--threshold", type=int, default=6, help="Image threshold")
    similarity.add_argument("--video-threshold", type=int, default=8, help="Video threshold")
    similarity.add_argument("--workers", type=int, default=None, metavar="N")
    similarity.add_argument("--semantic", action="store_true",
                            help="Also benchmark edited-copy discovery (requires DigUp)")
    similarity.add_argument("--semantic-duplicate-threshold", type=float, default=0.94)
    similarity.add_argument("--decider", action="store_true",
                            help="Judge edited-copy candidates with Decider (implies --semantic)")

    crops_bench = sub.add_parser(
        "benchmark-crops",
        help="Evaluate border crop detection against a labeled crop manifest",
    )
    crops_bench.add_argument(
        "manifest",
        help="JSON manifest produced by `dedupe decisions export-crops`",
    )
    crops_bench.add_argument(
        "--level",
        default="balanced",
        choices=("conservative", "balanced", "aggressive"),
        help="Crop aggressiveness level to evaluate (default balanced)",
    )
    crops_bench.add_argument(
        "--include-missing",
        action="store_true",
        help="Evaluate manifest entries even when the file check cannot confirm presence",
    )
    crops_bench.add_argument(
        "--json",
        dest="json_out",
        nargs="?",
        const="-",
        default=None,
        metavar="FILE",
        help="Print JSON report to stdout, or write JSON to FILE",
    )

    decisions = sub.add_parser(
        "decisions",
        help="Summarize or export logged crop and distinct review decisions",
    )
    decisions_sub = decisions.add_subparsers(dest="decisions_command", required=True)

    def _add_decision_log(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--log",
            default=None,
            metavar="FILE",
            help="Decision log (default: ~/.local/state/dedupe/decision-log.jsonl)",
        )

    decisions_summary = decisions_sub.add_parser(
        "summary", help="Acceptance rates and label counts from the decision log"
    )
    _add_decision_log(decisions_summary)
    decisions_summary.add_argument("--json", action="store_true", help="Print machine-readable JSON")

    decisions_benchmark = decisions_sub.add_parser(
        "export-benchmark",
        help="Write marked-distinct pairs as a benchmark-similarity manifest (negatives only)",
    )
    decisions_benchmark.add_argument("output", metavar="OUTPUT", help="Manifest JSON to write")
    decisions_benchmark.add_argument(
        "--include-group", action="store_true",
        help="Also export pairs expanded from whole-group decisions",
    )
    decisions_benchmark.add_argument(
        "--include-backfill", action="store_true",
        help="Also export pairs never shown together (dissolution backfill)",
    )
    decisions_benchmark.add_argument(
        "--include-missing", action="store_true",
        help="Keep pairs whose files are no longer on disk (benchmark will refuse them)",
    )
    _add_decision_log(decisions_benchmark)

    decisions_crops = decisions_sub.add_parser(
        "export-crops", help="Write standing crop verdicts (applied/skipped/undone) as JSON"
    )
    decisions_crops.add_argument("output", metavar="OUTPUT", help="JSON file to write")
    _add_decision_log(decisions_crops)

    return p


def cmd_scan(args: argparse.Namespace) -> int:
    low_resolution_bounds = {
        "images": args.low_resolution_image_max_mp,
        "gifs": args.low_resolution_gif_max_mp,
        "videos": args.low_resolution_video_max_mp,
    }
    invalid_bound = next(
        (
            media_type
            for media_type in args.low_resolution_types
            if not math.isfinite(low_resolution_bounds[media_type])
            or low_resolution_bounds[media_type] <= 0
        ),
        None,
    )
    if invalid_bound:
        print(
            f"error: low-resolution {invalid_bound} megapixel bound must be positive",
            file=sys.stderr,
        )
        return 2

    def on_progress(prog) -> None:
        pct = ""
        if prog.files_found:
            pct = f" [{prog.files_processed}/{prog.files_found}]"
        print(f"\r{prog.phase}{pct}: {prog.message}    ", end="", flush=True)
        if prog.done:
            print()

    # First Ctrl+C asks the engine to stop at its next checkpoint (the same
    # cooperative cancel the web UI's Cancel button uses); a second one
    # interrupts immediately with the plain KeyboardInterrupt path in main().
    cancel_event = threading.Event()
    previous_sigint = signal.getsignal(signal.SIGINT)

    def _sigint_handler(signum, frame) -> None:
        if cancel_event.is_set():
            raise KeyboardInterrupt
        cancel_event.set()
        print(
            "\nCancelling after the current work item… (Ctrl+C again to stop now)",
            file=sys.stderr,
            flush=True,
        )

    signal.signal(signal.SIGINT, _sigint_handler)

    scan_kwargs = {
        "preferred_folders": args.prefer_folder,
        "protected_folders": args.protect_folder,
        "video_versions": args.video_versions,
        "exact": not args.no_exact,
        "similar": not args.no_similar,
        "semantic": args.semantic or args.decider,
        "semantic_threshold": args.semantic_threshold,
        "semantic_duplicate_threshold": args.semantic_duplicate_threshold,
        "semantic_full_speed": args.semantic_full_speed,
        "decider": args.decider,
        "find_no_humans": args.find_no_humans,
        "count_faces": args.count_faces,
        "find_black_borders": args.find_black_borders,
        "crop_aggressiveness": args.crop_aggressiveness,
        "find_low_resolution": not args.no_low_resolution,
        "low_resolution_images": "images" in args.low_resolution_types,
        "low_resolution_gifs": "gifs" in args.low_resolution_types,
        "low_resolution_videos": "videos" in args.low_resolution_types,
        "low_resolution_image_max_pixels": round(
            args.low_resolution_image_max_mp * 1_000_000
        ),
        "low_resolution_gif_max_pixels": round(
            args.low_resolution_gif_max_mp * 1_000_000
        ),
        "low_resolution_video_max_pixels": round(
            args.low_resolution_video_max_mp * 1_000_000
        ),
        "random_review_count": max(0, args.random_review_count),
        "human_backend": args.human_backend,
        "photon_model": args.photon_model,
        "include_images": not args.no_images,
        "include_gifs": not args.no_gifs,
        "include_videos": not args.no_videos,
        "include_hidden": args.hidden,
        "image_threshold": args.threshold,
        "video_threshold": args.video_threshold,
        "use_cache": not args.no_cache,
        "workers": args.workers,
        "exclusions": args.exclude,
        "progress": on_progress,
        "cancelled": cancel_event.is_set,
    }
    try:
        if args.parallel:
            result = run_scans_parallel(
                args.paths,
                max_streams=args.max_streams or None,
                **scan_kwargs,
            )
        else:
            result = run_scan(args.paths, **scan_kwargs)
    except InterruptedError:
        # The cooperative cancel landed at a checkpoint; in-flight stage work
        # is discarded, but every cache write the engine completed stands.
        print("\nscan cancelled", file=sys.stderr)
        return 130
    finally:
        signal.signal(signal.SIGINT, previous_sigint)

    apply_smart_select_all(result.groups, SmartRule(args.smart))
    print(summarize_scan(result))
    if args.count_faces:
        counted = [f for f in result.files if f.face_count is not None]
        with_faces = sum(1 for f in counted if f.face_count > 0)
        multi_face = sum(1 for f in counted if f.face_count > 1)
        print(
            f"Faces: {with_faces} file(s) with faces, "
            f"{multi_face} with more than one face ({len(counted)} analyzed)"
        )
    if args.find_black_borders:
        from .borders import suggested_crop

        crop_members = [
            member
            for group in result.groups
            if group.kind == GroupKind.CROP
            for member in group.members
        ]
        print(
            f"Crops: {len(crop_members)} file(s) could be cropped "
            f"({args.crop_aggressiveness}; review and apply crops in "
            "`dedupe ui`, Crop tab)"
        )
        for member in crop_members[:10]:
            box = suggested_crop(member, args.crop_aggressiveness)
            if box is not None:
                print(
                    f"  {member.path}: {box.width}×{box.height} -> "
                    f"{box.crop_width}×{box.crop_height}"
                    + (" (screenshot interface)" if box.chrome else "")
                )
        if len(crop_members) > 10:
            print(f"  … +{len(crop_members) - 10} more")
    if args.semantic or args.decider:
        sets = [g for g in result.groups if g.kind == GroupKind.SETS]
        print(
            f"Sets: {len(sets)} set(s) of look-alike images "
            f"({sum(len(g.members) for g in sets)} files; browse them in `dedupe ui`)"
        )
    diagnostics = result.diagnostics
    failed = sum(stage.failed for stage in diagnostics.stages.values())
    warnings = [
        warning
        for stage in diagnostics.stages.values()
        for warning in stage.warnings
    ]
    print(
        f"Diagnostics: {failed} failed across scan stages, "
        f"{diagnostics.cache_hits} cache hits, {diagnostics.total_duration_seconds:.2f}s"
    )
    for name, stage in diagnostics.stages.items():
        if stage.failed or stage.warnings:
            print(
                f"  {name}: {stage.failed} failed, {stage.skipped} skipped "
                f"({stage.unit})"
            )
    for warning in warnings[:10]:
        print(f"  warning: {warning}")
    if len(warnings) > 10:
        print(f"  … +{len(warnings) - 10} more warnings")

    if args.json_out:
        out = Path(args.json_out)
        out.write_text(json.dumps(result.to_dict(), indent=2), encoding="utf-8")
        print(f"Wrote {out}")

    if args.action != "none":
        dry = not args.execute
        if args.kinds != "all" and args.action == "isolate":
            print(
                "error: --kinds applies to trash/quarantine; "
                "use --isolate-kinds for isolate",
                file=sys.stderr,
            )
            return 2
        if args.kinds == "all":
            action_kinds = None
        elif args.kinds == "duplicates":
            action_kinds = {"exact", "similar"}
        else:
            action_kinds = {args.kinds}
        if args.action == "quarantine":
            if not args.quarantine_dir:
                print("error: --quarantine-dir required for quarantine", file=sys.stderr)
                return 2
            action_result = apply_actions(
                result.groups,
                action="quarantine",
                quarantine_dir=args.quarantine_dir,
                dry_run=dry,
                roots=result.roots,
                kinds=action_kinds,
                allow_cross_device=args.allow_cross_device,
            )
        elif args.action == "trash":
            action_result = apply_actions(
                result.groups,
                action="trash",
                dry_run=dry,
                roots=result.roots,
                kinds=action_kinds,
            )
        elif args.action == "isolate":
            kinds = None if args.isolate_kinds == "all" else {args.isolate_kinds}
            action_result = isolate_groups(
                result.groups,
                args.review_dir,  # None → inside scanned source
                mode=args.isolate_mode,
                kinds=kinds,
                dry_run=dry,
                roots=result.roots,
                allow_cross_device=args.allow_cross_device,
            )
        else:
            print(f"error: unknown action {args.action}", file=sys.stderr)
            return 2

        mode = "DRY-RUN" if dry else "EXECUTED"
        print(
            f"{mode} {args.action}: {action_result.success_count} ok, "
            f"{action_result.fail_count} failed"
        )
        if action_result.review_root:
            print(f"Review root: {action_result.review_root}")
            print(f"Group folders: {len(action_result.group_dirs)}")
        if action_result.log_path:
            print(f"Log: {action_result.log_path}")

    if args.ui:
        from .web.app import create_app, run_app

        app = create_app(initial_result=result)
        return run_app(app, port=args.port, open_browser=True)

    return 0


def cmd_ui(args: argparse.Namespace) -> int:
    from .models import ScanResult
    from .web.app import create_app, run_app

    initial = None
    if args.load:
        data = json.loads(Path(args.load).read_text(encoding="utf-8"))
        initial = ScanResult.from_dict(data)
    app = create_app(initial_result=initial)
    # run_app binds with reroute: a busy port moves the UI to the next free
    # port (announcing it), and only a blocking Dedupe UI refuses the start.
    return run_app(app, port=args.port, open_browser=not args.no_browser)


def cmd_isolate(args: argparse.Namespace) -> int:
    from .models import ScanResult

    data = json.loads(Path(args.json_file).read_text(encoding="utf-8"))
    result = ScanResult.from_dict(data)
    dry = not args.execute
    # argparse sets dry_run True if flag present; treat explicit --dry-run as force dry
    if getattr(args, "dry_run", False) and not args.execute:
        dry = True
    # Default for isolate subcommand: dry unless --execute
    if not args.execute:
        dry = True

    kinds = None if args.isolate_kinds == "all" else {args.isolate_kinds}
    action_result = isolate_groups(
        result.groups,
        args.review_dir,  # None → <scan root>/_Dedupe Review from JSON
        mode=args.isolate_mode,
        kinds=kinds,
        dry_run=dry,
        roots=result.roots,
        allow_cross_device=args.allow_cross_device,
    )
    mode = "DRY-RUN" if dry else "EXECUTED"
    print(
        f"{mode} isolate: {action_result.success_count} ok, "
        f"{action_result.fail_count} failed"
    )
    for item in action_result.items:
        if not item.ok:
            print(f"  failed: {item.path}: {item.error}")
    print(f"Review root: {action_result.review_root}")
    print(f"Group folders: {len(action_result.group_dirs)}")
    for d in action_result.group_dirs[:20]:
        print(f"  {d}")
    if len(action_result.group_dirs) > 20:
        print(f"  … +{len(action_result.group_dirs) - 20} more")
    if action_result.log_path:
        print(f"Log: {action_result.log_path}")
    return 0 if action_result.fail_count == 0 else 1


def cmd_undo(args: argparse.Namespace) -> int:
    from .receipts import ReceiptError

    try:
        result = undo_action(
            args.action_log,
            dry_run=not args.execute,
            receipt_dir=getattr(args, "log_dir", None),
        )
    except ReceiptError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    mode = "DRY-RUN" if result.dry_run else "EXECUTED"
    print(
        f"{mode} undo: {result.success_count} ok, {result.fail_count} failed"
    )
    for item in result.items:
        if not item.ok:
            print(f"  failed: {item.path} -> {item.destination}: {item.error}")
    if result.log_path:
        print(f"Receipt: {result.log_path}")
    return 0 if result.fail_count == 0 else 1


def _receipt_line(summary) -> str:
    when = (summary.started_at or "")[:19].replace("T", " ")
    tag = "preview" if summary.dry_run else "executed"
    flags = " undoable" if summary.undoable else ""
    return (
        f"{summary.id}  {when}  {summary.action:<16} {tag:<8} "
        f"{summary.success_count} ok / {summary.fail_count} failed  "
        f"{format_bytes(summary.bytes)}{flags}"
    )


def cmd_receipts(args: argparse.Namespace) -> int:
    from .receipts import (
        ReceiptError,
        list_receipts,
        load_receipt,
        prune_receipts,
        unreadable_receipt_paths,
    )

    if args.receipts_command == "list":
        summaries = list_receipts(
            args.log_dir,
            limit=args.limit or None,
            include_previews=not args.no_previews,
            undoable_only=args.undoable,
        )
        unreadable = unreadable_receipt_paths(args.log_dir)
        if unreadable:
            names = ", ".join(sorted(p.name for p in unreadable)[:5])
            suffix = f" (+{len(unreadable) - 5} more)" if len(unreadable) > 5 else ""
            print(
                f"warning: {len(unreadable)} unreadable receipt(s) not listed: "
                f"{names}{suffix}",
                file=sys.stderr,
            )
        if args.json:
            print(json.dumps([s.to_dict() for s in summaries], indent=2))
            return 0
        if not summaries:
            print("No action receipts found.")
            return 0
        for summary in summaries:
            print(_receipt_line(summary))
        return 0

    if args.receipts_command == "show":
        try:
            data = load_receipt(args.receipt, args.log_dir)
        except (ReceiptError, OSError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(data, indent=2))
            return 0
        print(f"Receipt: {data['id']}")
        print(f"Path: {data.get('log_path')}")
        print(f"Action: {data.get('action')} ({'dry-run' if data.get('dry_run') else 'executed'})")
        print(f"Started: {data.get('started_at')}  Completed: {data.get('completed_at')}")
        print(f"Result: {data.get('success_count')} ok, {data.get('fail_count')} failed")
        if data.get("review_root"):
            print(f"Review root: {data['review_root']}")
        items = data.get("items") or []
        shown = items if args.items in (0, None) else items[: args.items]
        for item in shown:
            status = "ok  " if item.get("ok") else "FAIL"
            detail = item.get("destination") if item.get("ok") else item.get("error")
            print(f"  [{status}] {item.get('path')} -> {detail}")
        if len(shown) < len(items):
            print(f"  … +{len(items) - len(shown)} more items")
        return 0

    if args.receipts_command == "prune":
        if args.older_than is None and args.keep is None and not args.drop_previews:
            print(
                "error: choose at least one of --older-than, --keep, --drop-previews",
                file=sys.stderr,
            )
            return 2
        pruned = prune_receipts(
            args.log_dir,
            older_than_days=args.older_than,
            keep=args.keep,
            drop_previews=args.drop_previews,
            dry_run=not args.execute,
        )
        if args.json:
            print(json.dumps(pruned.to_dict(), indent=2))
            return 0 if not pruned.errors else 1
        mode = "DRY-RUN" if pruned.dry_run else "EXECUTED"
        print(
            f"{mode} prune: {pruned.removed_count} receipts "
            f"({format_bytes(pruned.freed_bytes)}), {pruned.kept_count} kept"
        )
        for removed in pruned.removed[:20]:
            print(f"  {removed.id}  ({removed.reason})")
        if pruned.removed_count > 20:
            print(f"  … +{pruned.removed_count - 20} more")
        for error in pruned.errors:
            print(f"  error: {error}", file=sys.stderr)
        return 0 if not pruned.errors else 1

    print(f"error: unknown receipts command {args.receipts_command}", file=sys.stderr)
    return 2


def cmd_benchmark_humans(args: argparse.Namespace) -> int:
    from .human_benchmark import format_benchmark_report, run_human_benchmark

    try:
        report = run_human_benchmark(
            args.manifest,
            backends=args.backends,
            photon_model=args.photon_model,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(format_benchmark_report(report))
    if args.json_out:
        out = Path(args.json_out).expanduser()
        out.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"Wrote {out}")
    return 1 if any(r.get("error") for r in report["results"].values()) else 0


def cmd_rank_people(args: argparse.Namespace) -> int:
    from .people_score import least_likely_first_key, people_scoring_available, score_people
    from .scanner import inventory

    available, reason = people_scoring_available()
    if not available:
        print(f"error: {reason}", file=sys.stderr)
        return 2
    missing = [path for path in args.paths if not Path(path).expanduser().exists()]
    for path in missing:
        print(f"error: no such file or folder: {path}", file=sys.stderr)
    roots = [Path(path).expanduser() for path in args.paths if path not in missing]
    if not roots:
        return 2
    records = inventory(roots, include_hidden=args.include_hidden)
    cache = None
    if not args.no_cache:
        from .cache import HashCache, default_cache_path

        cache = HashCache(default_cache_path())
        cache.hydrate(records)
    total = len(records)

    def progress(done: int, pending: int) -> None:
        if pending and sys.stderr.isatty():
            print(f"\rScoring {done}/{pending}…", end="", file=sys.stderr, flush=True)

    try:
        scored_now = score_people(records, workers=args.workers, progress=progress)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        if sys.stderr.isatty():
            print("\r\033[K", end="", file=sys.stderr)
    if cache is not None:
        if scored_now:
            cache.store_all(scored_now)
        cache.close()
    ranked = sorted(records, key=least_likely_first_key)
    unscored = [record for record in ranked if record.people_score is None]
    ranked = [record for record in ranked if record.people_score is not None]
    if args.max_score is not None:
        ranked = [record for record in ranked if record.people_score <= args.max_score]
    if args.limit is not None:
        ranked = ranked[: max(0, args.limit)]
    if args.json:
        print(
            json.dumps(
                {
                    "files": [
                        {"path": record.path, "people_score": record.people_score}
                        for record in ranked
                    ],
                    "scanned": total,
                    "unscored": [record.path for record in unscored],
                },
                indent=2,
            )
        )
    else:
        for record in ranked:
            print(f"{record.people_score:.3f}  {record.path}")
        print(
            f"{len(ranked)} of {total} media files listed, least likely to show people first"
            + (f"; {len(unscored)} could not be scored" if unscored else ""),
            file=sys.stderr,
        )
    return 0 if not missing else 1


def cmd_benchmark_people(args: argparse.Namespace) -> int:
    from .human_benchmark import format_ranking_report, run_people_rank_benchmark

    try:
        report = run_people_rank_benchmark(args.manifest, workers=args.workers)
    except (ValueError, TypeError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(format_ranking_report(report))
    if args.json_out:
        out = Path(args.json_out).expanduser()
        out.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"Wrote {out}")
    return 0


def _executable_status(name: str) -> dict[str, object]:
    path = shutil.which(name)
    version = None
    if path:
        try:
            completed = subprocess.run(
                [path, "-version"], capture_output=True, text=True, timeout=5, check=False
            )
            first_line = (completed.stdout or completed.stderr).splitlines()
            version = first_line[0] if first_line else None
        except (OSError, subprocess.SubprocessError):
            pass
    return {"available": path is not None, "path": path, "version": version}


def _path_status(path: Path) -> dict[str, object]:
    """Check whether an application file can be created without touching that file."""
    parent = path.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
        writable = os.access(parent, os.W_OK)
    except OSError:
        writable = False
    return {"path": str(path), "writable": writable}


def collect_doctor_report() -> dict[str, object]:
    """Collect local diagnostics without scanning media or loading Photon."""
    import importlib
    import importlib.metadata
    required_modules = {
        "PIL": "Pillow",
        "imagehash": "ImageHash",
        "send2trash": "Send2Trash",
        "flask": "Flask",
    }
    imports: dict[str, dict[str, object]] = {}
    for module, distribution in required_modules.items():
        try:
            importlib.import_module(module)
            try:
                version = importlib.metadata.version(distribution)
            except importlib.metadata.PackageNotFoundError:
                version = None
            imports[module] = {
                "ok": True,
                "version": version,
            }
        except Exception as exc:
            imports[module] = {"ok": False, "error": str(exc)}

    from .cache import default_cache_path
    from .human_detection import YUNET_MODEL_PATH
    from .keep_decisions import default_keep_decisions_path
    from .review_session import default_review_session_path

    try:
        cv2 = importlib.import_module("cv2")
        opencv = {
            "available": True,
            "version": getattr(cv2, "__version__", None),
            "yunet_model": str(YUNET_MODEL_PATH),
            "yunet_ready": YUNET_MODEL_PATH.is_file(),
        }
    except Exception as exc:
        opencv = {"available": False, "error": str(exc), "yunet_ready": False}

    paths = {
        "cache": _path_status(default_cache_path()),
        "state": _path_status(default_review_session_path()),
        "keep_decisions": _path_status(default_keep_decisions_path()),
    }
    blockers = [f"cannot import {name}" for name, status in imports.items() if not status["ok"]]
    blockers.extend(
        f"{name} path is not writable" for name, status in paths.items() if not status["writable"]
    )
    return {
        "application": {"name": "dedupe", "version": application_version()},
        "python": {"version": platform.python_version(), "executable": sys.executable},
        "platform": {"system": platform.system(), "release": platform.release()},
        "imports": imports,
        "ffmpeg": _executable_status("ffmpeg"),
        "ffprobe": _executable_status("ffprobe"),
        "opencv": opencv,
        "decider": {"url": decider_url(), "available": decider_available()},
        "paths": paths,
        "core_ready": not blockers,
        "blockers": blockers,
    }


def cmd_doctor(args: argparse.Namespace) -> int:
    report = collect_doctor_report()
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        app = report["application"]
        python = report["python"]
        system = report["platform"]
        print(f"dedupe {app['version']}")
        print(f"Python {python['version']} ({python['executable']})")
        print(f"Platform: {system['system']} {system['release']}")
        for name, status in report["imports"].items():
            print(f"Import {name}: {'ok' if status['ok'] else 'MISSING'}")
        for name in ("ffmpeg", "ffprobe"):
            status = report[name]
            detail = status.get("version") or "not found"
            print(f"{name}: {detail}")
        cv = report["opencv"]
        print(
            f"OpenCV/YuNet (optional): "
            f"{'ready' if cv.get('available') and cv.get('yunet_ready') else 'not ready'}"
        )
        decider = report["decider"]
        print(
            f"Decider (optional): "
            f"{'ready' if decider['available'] else 'not running'} at {decider['url']}"
        )
        path_labels = {"cache": "Cache", "state": "State", "keep_decisions": "Keep decisions"}
        for name, status in report["paths"].items():
            label = path_labels.get(name, name.replace("_", " ").capitalize())
            print(f"{label} path: {status['path']} ({'writable' if status['writable'] else 'NOT writable'})")
        print(f"Core operation: {'ready' if report['core_ready'] else 'BLOCKED'}")
    return 0 if report["core_ready"] else 1


def _format_similarity_report(report: dict[str, object]) -> str:
    def pct(value: object) -> str:
        return "n/a" if value is None else f"{float(value) * 100:.1f}%"

    lines = [f"Similarity benchmark: {report['evaluated']}/{report['total']} pairs evaluated"]
    lines.append(f"False positives: {report['false_positives']}")
    lines.extend(f"  {a} <> {b}" for a, b in report["false_positive_pairs"])
    lines.append(f"False negatives: {report['false_negatives']}")
    lines.extend(f"  {a} <> {b}" for a, b in report["false_negative_pairs"])
    lines.append(
        f"Precision: {pct(report['precision'])}  Recall: {pct(report['recall'])}  "
        f"Runtime: {report['elapsed_seconds']:.2f}s"
    )
    if report["errors"]:
        lines.append(f"Errors: {report['errors']}")
    return "\n".join(lines)


def cmd_benchmark_similarity(args: argparse.Namespace) -> int:
    from .similarity_benchmark import run_similarity_benchmark

    try:
        report = run_similarity_benchmark(
            args.manifest,
            image_threshold=args.threshold,
            video_threshold=args.video_threshold,
            workers=args.workers,
            semantic=args.semantic or args.decider,
            semantic_duplicate_threshold=args.semantic_duplicate_threshold,
            decider=args.decider,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(_format_similarity_report(report))
    out = Path(args.json_out).expanduser()
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Wrote {out}")
    return 1 if report["errors"] else 0


def _format_crop_benchmark_report(report: dict[str, object]) -> str:
    def pct(value: object) -> str:
        return "n/a" if value is None else f"{float(value) * 100:.1f}%"

    neg = report["negatives"]
    pos = report["positives"]
    manual = report["manual"]
    lvl = report["level_agreement"]
    lines = [
        (
            f"Crop benchmark ({report['level']}): "
            f"{report['evaluated']}/{report['total_items']} evaluated "
            f"({report['missing_skipped']} missing skipped)"
        ),
        f"Negatives suppressed: {neg['suppressed']}/{neg['total']} ({pct(neg['suppression_rate'])})",
        f"Applied recall: {pos['detected']}/{pos['total']} ({pct(pos['recall'])})",
        f"Manual recall: {manual['detected']}/{manual['total']} ({pct(manual['recall'])})",
        f"Level monotonic: {lvl['monotonic_count']}/{report['evaluated']} ({pct(lvl['monotonic_rate'])})",
    ]
    overall_gt = report.get("overall_gt") or {}
    if overall_gt.get("count"):
        lines.append(
            f"Overall GT ({overall_gt['count']}): "
            f"mean IoU {overall_gt['mean_iou']}, "
            f"MAE {overall_gt['mae_px'].get('overall')}px"
        )
    return "\n".join(lines)


def cmd_benchmark_crops(args: argparse.Namespace) -> int:
    from .decision_log import benchmark_crops

    try:
        report = benchmark_crops(
            args.manifest,
            level=args.level,
            only_existing=not args.include_missing,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.json_out == "-":
        print(json.dumps(report, indent=2))
    elif args.json_out:
        out = Path(args.json_out).expanduser()
        out.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(_format_crop_benchmark_report(report))
        print(f"Wrote {out}")
    else:
        print(_format_crop_benchmark_report(report))
    return 0


def _format_decisions_summary(summary: dict) -> str:
    crop, distinct = summary["crop"], summary["distinct"]

    def rate(block: dict) -> str:
        value = block.get("acceptance_rate")
        return f"{value:.0%}" if isinstance(value, (int, float)) else "—"

    lines = [
        f"Decision log: {summary['events']} events"
        + (f", {summary['skipped_lines']} unreadable lines skipped" if summary["skipped_lines"] else ""),
        f"Crops: {crop['decided']} decided ({crop['labels']}), accepted {rate(crop)}",
    ]
    for name in (
        "by_kind", "by_media_type", "by_removed_fraction", "by_border_signature",
        "by_crop_level",
    ):
        for key, block in crop[name].items():
            lines.append(f"  {name.removeprefix('by_')}={key}: {block['decided']} decided, accepted {rate(block)}")
    if crop["applied_by_source"]:
        lines.append(f"  applied by source: {crop['applied_by_source']}")
    lines.append(
        f"  skip reasons: {crop['skip_reasons'] or '—'} ({crop['annotated_skips']} annotated)"
    )
    dist = distinct["phash_distance"]
    lines.append(
        f"Distinct: {distinct['current_pairs']} standing pairs "
        f"({distinct['by_label_scope']}), by basis {distinct['by_match_basis']}"
    )
    lines.append(
        f"  pHash distance over {dist['count']} pairs: "
        f"min {dist['min']}, mean {dist['mean']}, max {dist['max']}"
    )
    return "\n".join(lines)


def cmd_decisions(args: argparse.Namespace) -> int:
    from .decision_log import (
        benchmark_manifest,
        crop_manifest,
        read_decisions,
        summarize_decisions,
    )

    events, skipped = read_decisions(args.log)
    if args.decisions_command == "summary":
        summary = summarize_decisions(events, skipped_lines=skipped)
        print(json.dumps(summary, indent=2) if args.json else _format_decisions_summary(summary))
        return 0
    if args.decisions_command == "export-benchmark":
        scopes = ["pair"]
        if args.include_group:
            scopes.append("group")
        if args.include_backfill:
            scopes.append("backfill")
        manifest = benchmark_manifest(
            events, scopes=tuple(scopes), only_existing=not args.include_missing
        )
        out = Path(args.output).expanduser()
        out.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        print(
            f"Wrote {len(manifest['pairs'])} distinct pairs to {out} "
            f"({manifest['missing_skipped']} skipped: file no longer on disk)"
        )
        return 0
    if args.decisions_command == "export-crops":
        manifest = crop_manifest(events)
        out = Path(args.output).expanduser()
        out.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        verdicts: dict[str, int] = {}
        for item in manifest["items"]:
            verdicts[item["decision"]] = verdicts.get(item["decision"], 0) + 1
        print(f"Wrote {len(manifest['items'])} crop verdicts to {out} ({verdicts})")
        return 0
    print(f"error: unknown decisions command {args.decisions_command}", file=sys.stderr)
    return 2


_COMMANDS = frozenset(
    {
        "scan",
        "ui",
        "isolate",
        "undo",
        "receipts",
        "benchmark-humans",
        "doctor",
        "benchmark-crops",
        "benchmark-similarity",
        "rank-people",
        "benchmark-people",
        "decisions",
    }
)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args_list = list(sys.argv[1:] if argv is None else argv)
    # `dedupe <path>...` is shorthand for `dedupe scan <path>...` (no web UI).
    if args_list and not args_list[0].startswith("-") and args_list[0] not in _COMMANDS:
        args_list.insert(0, "scan")
    args = parser.parse_args(args_list)
    try:
        return _dispatch(parser, args)
    except KeyboardInterrupt:
        print("\ncancelled", file=sys.stderr)
        return 130


def _dispatch(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if args.command == "scan":
        return cmd_scan(args)
    if args.command == "ui":
        return cmd_ui(args)
    if args.command == "isolate":
        return cmd_isolate(args)
    if args.command == "undo":
        return cmd_undo(args)
    if args.command == "receipts":
        return cmd_receipts(args)
    if args.command == "benchmark-humans":
        return cmd_benchmark_humans(args)
    if args.command == "doctor":
        return cmd_doctor(args)
    if args.command == "benchmark-crops":
        return cmd_benchmark_crops(args)
    if args.command == "benchmark-similarity":
        return cmd_benchmark_similarity(args)
    if args.command == "rank-people":
        return cmd_rank_people(args)
    if args.command == "benchmark-people":
        return cmd_benchmark_people(args)
    if args.command == "decisions":
        return cmd_decisions(args)
    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
