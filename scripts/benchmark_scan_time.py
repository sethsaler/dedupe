#!/usr/bin/env python3
"""Generate self-contained media and time full scans; run unchanged on both revisions.

    python scripts/benchmark_scan_time.py generate /tmp/media-bench
    python scripts/benchmark_scan_time.py scan /tmp/media-bench/exports /tmp/cache.sqlite3

Use a fresh cache for a cold scan; reuse it for a warm full scan. Generation and
interpreter startup are not timed. The result digest covers groups, including
keepers, selected paths, and explanations (not progress, timings or cache hits).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import time
from pathlib import Path


def generate(root: Path) -> None:
    import numpy as np
    from PIL import Image

    exports = root / "exports"
    large_exports = root / "exports-72"
    mixed = root / "mixed"
    videos = root / "videos"
    for directory in (exports, large_exports, mixed, videos):
        directory.mkdir(parents=True, exist_ok=False)
    with Image.open(Path(__file__).resolve().parents[1] / "tests/fixtures/astronaut.png") as image:
        # Distinct JPEG encodings of the same photograph, not byte copies.
        for quality in range(24, 96):
            name = f"export-{quality}.jpg"
            image.save(large_exports / name, quality=quality)
            if quality >= 60:
                shutil.copyfile(large_exports / name, exports / name)
        for quality in (65, 80, 92):
            shutil.copyfile(exports / f"export-{quality}.jpg", mixed / f"export-{quality}.jpg")
        image.save(mixed / "original.png")
        frames = [
            image.resize((160, 160)),
            image.transpose(Image.Transpose.FLIP_LEFT_RIGHT).resize((160, 160)),
        ]
        frames[0].save(
            mixed / "animation.gif", save_all=True, append_images=frames[1:], duration=150
        )
        shutil.copyfile(mixed / "animation.gif", mixed / "copy.gif")
    rng = np.random.default_rng(42)
    for i in range(20):
        Image.fromarray(rng.integers(0, 256, (288, 384, 3), dtype=np.uint8)).save(
            mixed / f"unique-{i}.jpg"
        )
    for i, (source, crf) in enumerate([("testsrc2", 18), ("testsrc2", 27), ("smptebars", 23)]):
        name = f"clip-{i}.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"{source}=size=320x240:rate=24",
                "-t",
                "7",
                "-c:v",
                "libx264",
                "-threads",
                "1",
                "-crf",
                str(crf),
                str(videos / name),
            ],
            check=True,
        )
        shutil.copyfile(videos / name, mixed / name)


def scan(root: Path, cache: Path) -> None:
    from dedupe.engine import run_scan

    start = time.perf_counter()
    result = run_scan([root], cache_path=cache, workers=2, random_review_count=0)
    elapsed = time.perf_counter() - start
    groups = sorted((g.to_dict() for g in result.groups), key=lambda g: g["id"])
    digest = hashlib.sha256(json.dumps(groups, sort_keys=True).encode()).hexdigest()
    print(
        json.dumps(
            {
                "seconds": round(elapsed, 4),
                "files": len(result.files),
                "groups": len(groups),
                "group_digest": digest,
                "errors": result.errors,
                "cache_hits": result.diagnostics.cache_hits,
                "stages": {
                    k: round(v.duration_seconds, 4) for k, v in result.diagnostics.stages.items()
                },
            }
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("generate").add_argument("root", type=Path)
    run = commands.add_parser("scan")
    run.add_argument("root", type=Path)
    run.add_argument("cache", type=Path)
    args = parser.parse_args()
    if args.command == "generate":
        generate(args.root)
    else:
        scan(args.root, args.cache)
