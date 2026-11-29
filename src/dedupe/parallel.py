"""Parallel map helpers for hashing stages.

Defaults are intentionally conservative so a multi-thousand-file scan
does not pin every core or flood RAM/disk with unbounded work.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, ThreadPoolExecutor, wait
from typing import Literal, TypeVar

T = TypeVar("T")
R = TypeVar("R")

Backend = Literal["thread", "process"]

# Auto worker budget: leave headroom for UI/OS, never use every logical core.
DEFAULT_WORKERS_CAP = 12
# Concurrent full-file reads (SHA-256 of large videos is disk-bound).
DEFAULT_EXACT_WORKERS_CAP = 4
# Concurrent image decodes (Pillow + pHash are CPU + RAM heavy on big JPEGs/HEIC).
# Bounds the automatic budget only; an explicit worker count is used as given.
DEFAULT_IMAGE_WORKERS_CAP = 12
# Direct-seek fingerprint jobs are short-lived; four keeps modern SSDs/CPUs busy
# without returning to the contention caused by parallel full-timeline decodes.
DEFAULT_VIDEO_WORKERS_CAP = 4
# Concurrent OpenCV detector instances. Photon remains serial because its local
# model is substantially heavier and does not promise thread-safe inference.
DEFAULT_HUMAN_WORKERS_CAP = 4


def resolve_workers(
    workers: int | None,
    *,
    cap: int | None = None,
) -> int:
    """
    Normalize a workers setting.

    - None / 0 / negative → auto: min(cpu-1, DEFAULT_WORKERS_CAP), at least 1
    - positive → that many workers (at least 1), then optional stage ``cap``
    """
    if workers is None or workers <= 0:
        cpu = os.cpu_count() or 1
        # Leave one logical core free so the machine stays responsive.
        n = max(1, cpu - 1) if cpu > 2 else max(1, cpu)
        n = min(n, DEFAULT_WORKERS_CAP)
    else:
        n = max(1, int(workers))

    if cap is not None:
        n = min(n, max(1, int(cap)))
    return n


def stage_workers(workers: int | None, *, cap: int) -> int:
    """Worker count for a stage whose cap bounds only the automatic budget.

    An automatic budget is clamped to ``cap``, which keeps a default scan
    light on memory. A count the user chose is their budget: it is used as
    given, so a machine with spare cores is not held to the default.
    """
    if workers is None or workers <= 0:
        return resolve_workers(None, cap=cap)
    return max(1, int(workers))


def split_cpu_budget(total: int, stages: int) -> int:
    """Per-stage worker budget when several CPU-bound stages run concurrently.

    Image hashing, OpenCV person detection, and face counting are all
    image-decode + CPU work. When more than one runs at the same time, each
    gets an equal share of the overall budget so the combined thread count
    stays within the machine-wide budget instead of every stage claiming its
    full private cap. A stage never drops below 2 workers (when the total
    budget allows): multi-folder scans divide the budget per stream first, and
    a second division down to 1 worker would serialize a CPU-bound stage.
    """
    if stages <= 1:
        return max(1, int(total))
    if total < 2:
        return 1
    return max(2, int(total) // stages)


def _run_chunk(
    fn: Callable[[T], R],
    chunk: Sequence[T],
    cancelled: Callable[[], bool] | None = None,
) -> list[R]:
    out: list[R] = []
    for item in chunk:
        if cancelled and cancelled():
            raise InterruptedError("scan cancelled")
        out.append(fn(item))
    return out


def map_parallel(
    fn: Callable[[T], R],
    items: Sequence[T],
    *,
    workers: int = 1,
    backend: Backend = "thread",
    progress: Callable[[int, int], None] | None = None,
    progress_every: int = 1,
    cancelled: Callable[[], bool] | None = None,
    chunk_size: int = 1,
) -> list[R]:
    """
    Map ``fn`` over ``items``, preserving order.

    When ``workers <= 1`` or there is only one task, runs sequentially
    (no pool overhead). Progress is ``progress(done, total)``.

    For large item lists, only keeps ~2×workers futures in flight so we
    do not allocate tens of thousands of Future objects or queue unbounded
    disk/CPU work. Passing ``chunk_size > 1`` batches small jobs per future.
    """
    if not items:
        return []

    n = len(items)
    every = max(1, progress_every)
    step = max(1, int(chunk_size))

    if workers <= 1 or n == 1 or n <= step:
        results: list[R] = []
        for i, item in enumerate(items):
            if cancelled and cancelled():
                raise InterruptedError("scan cancelled")
            results.append(fn(item))
            done = i + 1
            if progress and (done % every == 0 or done == n):
                progress(done, n)
        return results

    Executor = ThreadPoolExecutor if backend == "thread" else ProcessPoolExecutor
    ordered: list[R | None] = [None] * n
    done = 0
    chunk_cancelled = cancelled if backend == "thread" else None
    if step > 1:
        tasks: list[tuple[int, Sequence[T]]] = [
            (start, items[start : start + step]) for start in range(0, n, step)
        ]
    else:
        tasks = []
    task_count = len(tasks) if step > 1 else n
    pool_workers = max(1, min(workers, task_count))
    # Bound in-flight work: enough to keep cores busy, not enough to thrash.
    window = max(pool_workers * 2, pool_workers)
    next_i = 0
    inflight: dict = {}

    ex = Executor(max_workers=pool_workers)

    def _submit_more() -> None:
        nonlocal next_i
        while next_i < task_count and len(inflight) < window:
            if step > 1:
                start, chunk = tasks[next_i]
                fut = ex.submit(_run_chunk, fn, chunk, chunk_cancelled)
                inflight[fut] = (start, len(chunk))
            else:
                fut = ex.submit(fn, items[next_i])
                inflight[fut] = (next_i, 1)
            next_i += 1

    try:
        _submit_more()
        while inflight:
            if cancelled and cancelled():
                raise InterruptedError("scan cancelled")
            # Poll cancellation even when every running job is blocked in a
            # decoder or subprocess. Without a timeout Cancel waits for a job.
            finished, _ = wait(
                inflight.keys(),
                timeout=0.1 if cancelled else None,
                return_when=FIRST_COMPLETED,
            )
            for fut in finished:
                if cancelled and cancelled():
                    raise InterruptedError("scan cancelled")
                start, count = inflight.pop(fut)
                res = fut.result()
                if step > 1:
                    chunk_out = res  # type: ignore[assignment]
                    ordered[start : start + count] = chunk_out
                else:
                    ordered[start] = res  # type: ignore[assignment]
                prev_bucket = done // every
                done += count
                if progress and (done // every > prev_bucket or done == n):
                    progress(done, n)
            _submit_more()
    except BaseException:
        # Cancel/error path: drop queued work and return promptly instead of
        # blocking on shutdown(wait=True) — a running work item (e.g. an
        # ffmpeg extract with a 60–180s timeout) would otherwise make cancel
        # hang. For process pools, terminate lingering worker processes too.
        for fut in list(inflight):
            fut.cancel()
        procs = (
            list((getattr(ex, "_processes", None) or {}).values())
            if backend == "process"
            else []
        )
        ex.shutdown(wait=False, cancel_futures=True)
        for proc in procs:
            try:
                if proc.is_alive():
                    proc.terminate()
            except Exception:
                pass
        if procs:
            deadline = time.monotonic() + 0.5
            for proc in procs:
                try:
                    if proc.is_alive():
                        remaining = max(0.0, deadline - time.monotonic())
                        proc.join(timeout=remaining)
                except Exception:
                    pass
            for proc in procs:
                try:
                    if proc.is_alive():
                        proc.kill()
                        proc.join(timeout=0.5)
                except Exception:
                    pass
        raise
    else:
        ex.shutdown(wait=True)

    return ordered  # type: ignore[return-value]
