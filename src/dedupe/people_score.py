"""People likelihood: a continuous 0–1 score for "does this file show a person?"

The Non-Human review answers a yes/no question with a recall-first detector
stack. That is the right shape for a safety filter, but it cannot *order* a
set of files, and on ordinary photos it says "person" almost everywhere. This
module answers a different question — which files are *least* likely to show
people — so any set of files can be sorted with the likeliest deletions first.

The score is the highest "person" confidence from the bundled YOLOX-tiny COCO
detector (Apache-2.0, Megvii), run once per image at 512 px through OpenCV's
DNN module. Videos take the maximum over a few evenly spaced frames; GIFs over
first / middle / last.

How it was chosen (labeled COCO val2017 sample, 500 images tuned on, 500 held
out, half with people from frame-filling to tiny and distant): ranking
non-human files first, the current OpenCV presence detector scores average
precision 0.54 (it flags 98% of people-free photos as "person"); YOLOX-S at
640 px 0.980; YOLOX-tiny at 512 px 0.982 at 0.18 s per photo. Larger inputs,
tiling, mirrored passes, int8 weights, and fusing face/HOG/segmentation
signals did not improve held-out ranking. ``dedupe benchmark-people`` reruns
the measurement on any labeled manifest.

A score is advice for ordering a review, never a deletion decision: nothing is
selected or removed because of it.
"""

from __future__ import annotations

import hashlib
import inspect
import os
import subprocess
import tempfile
import threading
from collections.abc import Callable
from functools import lru_cache
from itertools import pairwise
from pathlib import Path

from .image_frames import animation_frame_count
from .media_details import ensure_heif_registered
from .models import FileRecord, MediaType
from .parallel import DEFAULT_HUMAN_WORKERS_CAP, map_parallel, resolve_workers

ProgressCb = Callable[[int, int], None]

PEOPLE_SCORE_VERSION = "people-score-v1"
NON_PERSON_COVERAGE_VERSION = "non-person-box-union-v1"
COVERAGE_CONFIDENCE = 0.3
PersonBox = tuple[float, float, float, float]
PEOPLE_MODEL_PATH = Path(__file__).parent / "assets" / "person_detection_yolox_tiny.onnx"
PEOPLE_MODEL_SHA256 = "427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7"
PEOPLE_INPUT_SIZE = 512
# Decode a little above the network input so the letterbox resize, not the
# JPEG draft scaler, does the final downsampling.
PEOPLE_DECODE_MAX_SIDE = PEOPLE_INPUT_SIZE * 2
PEOPLE_VIDEO_FRAMES = 5
PEOPLE_VIDEO_FRAME_WIDTH = 640
PEOPLE_MEDIA_TYPES = (MediaType.IMAGE, MediaType.GIF, MediaType.VIDEO)
# COCO class 0 is "person"; YOLOX rows are [cx, cy, w, h, objectness, 80 classes].
_PERSON_COLUMN = 5
_STRIDES = (8, 16, 32)
_PAD_VALUE = 114.0


def people_score_signature() -> str:
    """Identify the scorer so cached scores from another model are not reused."""
    return "|".join(
        (
            PEOPLE_SCORE_VERSION,
            f"yolox-tiny={PEOPLE_MODEL_SHA256[:12]}",
            f"input={PEOPLE_INPUT_SIZE}",
            "channels=bgr",
            f"video-frames={PEOPLE_VIDEO_FRAMES}",
        )
    )


def has_current_people_score(record: FileRecord) -> bool:
    return (
        record.people_score is not None
        and record.people_score_signature == people_score_signature()
    )


def non_person_coverage_signature() -> str:
    return (
        f"{people_score_signature()}|{NON_PERSON_COVERAGE_VERSION}"
        f"|confidence={COVERAGE_CONFIDENCE}|animation=first-middle-last"
    )


def has_current_non_person_coverage(record: FileRecord) -> bool:
    return (
        record.non_person_coverage is not None
        and record.non_person_coverage_signature == non_person_coverage_signature()
    )


def non_person_coverage(boxes: list[PersonBox]) -> float:
    """Percentage outside the union of clipped, frame-relative person boxes."""
    # Sweep slabs delimited by box edges, merging vertical spans within each.
    clipped = []
    for x0, y0, x1, y1 in boxes:
        left, top, right, bottom = max(0.0, x0), max(0.0, y0), min(1.0, x1), min(1.0, y1)
        if left < right and top < bottom:
            clipped.append((left, top, right, bottom))
    edges = sorted({edge for left, _, right, _ in clipped for edge in (left, right)})
    area = 0.0
    for left, right in pairwise(edges):
        spans = sorted((y0, y1) for x0, y0, x1, y1 in clipped if x0 < right and x1 > left)
        height = end = 0.0
        for top, bottom in spans:
            height += max(0.0, bottom - max(top, end))
            end = max(end, bottom)
        area += (right - left) * height
    return 100.0 * (1.0 - min(1.0, area))


@lru_cache(maxsize=16)
def _cached_file_sha256(path_str: str, mtime_ns: int, size: int) -> str:
    with open(path_str, "rb") as model_file:
        return hashlib.file_digest(model_file, "sha256").hexdigest()


def verify_model_sha256(
    path: Path,
    expected_sha256: str,
    *,
    missing_error: str,
    integrity_error: str,
) -> None:
    """Verify a bundled ONNX model file once per process per (path, mtime, size)."""
    try:
        if not path.is_file():
            raise RuntimeError(missing_error)
        stat = path.stat()
    except OSError as exc:
        raise RuntimeError(missing_error) from exc
    if _cached_file_sha256(str(path), stat.st_mtime_ns, stat.st_size) != expected_sha256:
        raise RuntimeError(integrity_error)


def people_scoring_available() -> tuple[bool, str | None]:
    """(available, reason) without loading the model."""
    try:
        import cv2  # noqa: F401
    except ImportError:
        return False, "people scoring requires OpenCV; install with `pip install -e '.[human]'`"
    if not PEOPLE_MODEL_PATH.is_file():
        return False, "the bundled person-detection model is missing"
    return True, None


class PeopleScorer:
    """One YOLOX network. OpenCV nets are not thread-safe: one per thread."""

    def __init__(self, *, cv_threads: int = 1) -> None:
        try:
            import cv2
            import numpy as np
        except ImportError as exc:
            raise RuntimeError(
                "people scoring requires OpenCV; install with `pip install -e '.[human]'`"
            ) from exc
        if hasattr(cv2, "setNumThreads"):
            cv2.setNumThreads(max(1, int(cv_threads)))
        verify_model_sha256(
            PEOPLE_MODEL_PATH,
            PEOPLE_MODEL_SHA256,
            missing_error="the bundled person-detection model is missing",
            integrity_error="the bundled person-detection model failed its integrity check",
        )
        self.cv2 = cv2
        self.np = np
        try:
            self.net = cv2.dnn.readNet(str(PEOPLE_MODEL_PATH))
        except cv2.error as exc:
            raise RuntimeError(f"the person-detection model could not start: {exc}") from exc
        # The anchor grid both shape-checks the bundled model and decodes
        # box geometry for person_boxes().
        grids = []
        strides = []
        for stride in _STRIDES:
            cells = PEOPLE_INPUT_SIZE // stride
            xv, yv = np.meshgrid(np.arange(cells), np.arange(cells))
            grids.append(np.stack((xv, yv), 2).reshape(-1, 2))
            strides.extend([stride] * (cells * cells))
        self._grid = np.concatenate(grids).astype(np.float32)
        self._stride = np.array(strides, dtype=np.float32)[:, None]
        self._anchor_count = len(strides)
        self._out_names = self.net.getUnconnectedOutLayersNames()
        self._input_buf = np.full(
            (1, 3, PEOPLE_INPUT_SIZE, PEOPLE_INPUT_SIZE), _PAD_VALUE, dtype=np.float32
        )

    def _forward(self, rgb):
        """One network pass; returns ``(output, letterbox_ratio)``."""
        cv2 = self.cv2
        height, width = rgb.shape[:2]
        size = PEOPLE_INPUT_SIZE
        ratio = min(size / height, size / width)
        resized = cv2.resize(
            rgb,
            (max(1, int(width * ratio)), max(1, int(height * ratio))),
            interpolation=cv2.INTER_AREA if ratio < 1.0 else cv2.INTER_LINEAR,
        )
        rh, rw = resized.shape[:2]
        buf = self._input_buf
        if rh < size:
            buf[0, :, rh:, :] = _PAD_VALUE
        if rw < size:
            buf[0, :, :rh, rw:] = _PAD_VALUE
        # The released YOLOX weights expect OpenCV-style BGR, 0–255, unnormalized.
        buf[0, 0, :rh, :rw] = resized[:, :, 2]
        buf[0, 1, :rh, :rw] = resized[:, :, 1]
        buf[0, 2, :rh, :rw] = resized[:, :, 0]
        self.net.setInput(buf)
        output = self.net.forward(self._out_names)[0][0]
        if output.shape[0] != self._anchor_count:
            raise RuntimeError("unexpected person-detection model output")
        return output, ratio

    def score_rgb(self, rgb) -> float:
        """Highest person confidence (objectness × class) in one RGB frame."""
        if not rgb.shape[0] or not rgb.shape[1]:
            return 0.0
        output, _ratio = self._forward(rgb)
        scores = output[:, 4] * output[:, _PERSON_COLUMN]
        return float(max(0.0, min(1.0, scores.max())))

    def person_boxes(self, rgb, *, threshold: float = 0.3) -> list[PersonBox]:
        """Person boxes in ``rgb`` as fractions ``(x0, y0, x1, y1)``.

        YOLOX rows are grid-relative: centers decode as
        ``(raw + grid) * stride`` and sizes as ``exp(raw) * stride`` in
        letterboxed input pixels, then scale back by the letterbox ratio.
        Overlapping duplicates are merged with standard NMS.
        """
        height, width = rgb.shape[:2]
        if not height or not width:
            return []
        output, ratio = self._forward(rgb)
        scores = output[:, 4] * output[:, _PERSON_COLUMN]
        return self._decode_boxes(output, scores, ratio, width, height, threshold)

    def frame_metrics(self, rgb) -> tuple[float, float]:
        """Compute presence confidence and non-person area in a single model pass."""
        height, width = rgb.shape[:2]
        output, ratio = self._forward(rgb)
        scores = output[:, 4] * output[:, _PERSON_COLUMN]
        boxes = self._decode_boxes(output, scores, ratio, width, height, COVERAGE_CONFIDENCE)
        return float(max(0.0, min(1.0, scores.max()))), non_person_coverage(boxes)

    def _decode_boxes(self, output, scores, ratio, width, height, threshold) -> list[PersonBox]:
        cv2, np = self.cv2, self.np
        keep = scores >= threshold
        if not keep.any():
            return []
        kept_output = output[keep]
        kept_grid = self._grid[keep]
        kept_stride = self._stride[keep]
        kept_scores = scores[keep]
        xy = (kept_output[:, :2] + kept_grid) * kept_stride
        wh = np.exp(np.clip(kept_output[:, 2:4], -20.0, 20.0)) * kept_stride
        corners = np.stack(
            [
                (xy[:, 0] - wh[:, 0] / 2) / ratio,
                (xy[:, 1] - wh[:, 1] / 2) / ratio,
                wh[:, 0] / ratio,
                wh[:, 1] / ratio,
            ],
            axis=1,
        )
        chosen = cv2.dnn.NMSBoxes(corners.tolist(), kept_scores.tolist(), threshold, 0.45)
        boxes = []
        for index in np.ravel(chosen):
            x, y, w, h = (float(value) for value in corners[index])
            boxes.append((
                min(1.0, max(0.0, x / width)),
                min(1.0, max(0.0, y / height)),
                min(1.0, max(0.0, (x + w) / width)),
                min(1.0, max(0.0, (y + h) / height)),
            ))
        return boxes


def _image_frames(path: Path, max_frames: int):
    import numpy as np
    from PIL import Image, ImageOps

    ensure_heif_registered()
    with Image.open(path) as image:
        image.draft("RGB", (PEOPLE_DECODE_MAX_SIDE, PEOPLE_DECODE_MAX_SIDE))
        count = animation_frame_count(image)
        indexes = sorted({0, count // 2, count - 1})[:max_frames] if count > 1 else [0]
        for index in indexes:
            image.seek(index)
            frame = ImageOps.exif_transpose(image) if count == 1 else image
            rgb = frame.convert("RGB")
            rgb.thumbnail((PEOPLE_DECODE_MAX_SIDE, PEOPLE_DECODE_MAX_SIDE))
            yield np.asarray(rgb)


MAX_CONSECUTIVE_VIDEO_TIMEOUTS = 2


def call_with_cancelled(
    fn: Callable,
    *args,
    cancelled: Callable[[], bool] | None = None,
    **kwargs,
):
    """Invoke ``fn`` passing ``cancelled=cancelled`` only when its signature accepts it.

    Keeps callers compatible with both cancellation-aware video helpers and
    older / monkeypatched stubs whose signatures do not declare ``cancelled``.
    """
    if cancelled is not None:
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        if "cancelled" in params or any(
            param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
        ):
            kwargs["cancelled"] = cancelled
    return fn(*args, **kwargs)


def _video_frames(
    record: FileRecord,
    *,
    cancelled: Callable[[], bool] | None = None,
):
    import numpy as np
    from PIL import Image

    from .similar_video import (
        _extract_frames,
        _extract_seek_frame_ppm,
        _extract_seek_frames_ppm,
        _ppm_to_rgb_array,
        ffmpeg_available,
        probe_video,
    )

    if cancelled and cancelled():
        raise InterruptedError("scan cancelled")
    if not ffmpeg_available():
        raise RuntimeError("people scoring for videos requires ffmpeg")
    duration = record.duration
    if duration is None or duration <= 0:
        duration, width, height = call_with_cancelled(
            probe_video, record.path, cancelled=cancelled
        )
        record.duration = duration or record.duration
        record.width = width or record.width
        record.height = height or record.height
    if duration and duration > 0:
        count = PEOPLE_VIDEO_FRAMES
        timestamps = [(index + 0.5) * duration / count for index in range(count)]
        if cancelled and cancelled():
            raise InterruptedError("scan cancelled")
        try:
            ppms = call_with_cancelled(
                _extract_seek_frames_ppm,
                record.path,
                timestamps,
                frame_width=PEOPLE_VIDEO_FRAME_WIDTH,
                cancelled=cancelled,
            )
        except (subprocess.TimeoutExpired, TimeoutError):
            ppms = []
        if len(ppms) != len(timestamps):
            ppms = []
            consecutive_timeouts = 0
            for timestamp in timestamps:
                if cancelled and cancelled():
                    raise InterruptedError("scan cancelled")
                try:
                    ppm = call_with_cancelled(
                        _extract_seek_frame_ppm,
                        record.path,
                        timestamp,
                        frame_width=PEOPLE_VIDEO_FRAME_WIDTH,
                        cancelled=cancelled,
                    )
                except (subprocess.TimeoutExpired, TimeoutError):
                    consecutive_timeouts += 1
                    if consecutive_timeouts >= MAX_CONSECUTIVE_VIDEO_TIMEOUTS:
                        break
                    continue
                if ppm is None:
                    consecutive_timeouts += 1
                    if consecutive_timeouts >= MAX_CONSECUTIVE_VIDEO_TIMEOUTS:
                        break
                    continue
                consecutive_timeouts = 0
                ppms.append(ppm)
        if not ppms:
            raise RuntimeError("no video frames could be decoded")
        for ppm in ppms:
            if cancelled and cancelled():
                raise InterruptedError("scan cancelled")
            yield _ppm_to_rgb_array(ppm)
        return

    with tempfile.TemporaryDirectory(prefix="dedupe-people-video-") as tmp:
        frame_paths = call_with_cancelled(
            _extract_frames,
            record.path,
            Path(tmp),
            max_frames=PEOPLE_VIDEO_FRAMES,
            frame_width=PEOPLE_VIDEO_FRAME_WIDTH,
            require_complete=True,
            cancelled=cancelled,
        )
        if not frame_paths:
            raise RuntimeError("no video frames could be decoded")
        for frame_path in frame_paths:
            if cancelled and cancelled():
                raise InterruptedError("scan cancelled")
            with Image.open(frame_path) as image:
                yield np.asarray(image.convert("RGB"))


def score_record(
    record: FileRecord,
    scorer: PeopleScorer,
    *,
    cancelled: Callable[[], bool] | None = None,
) -> float | None:
    """Populate both metrics in place; unreadable files keep any prior current results."""
    if cancelled and cancelled():
        raise InterruptedError("scan cancelled")
    if not has_current_people_score(record):
        record.people_score = None
        record.people_score_signature = None
    if not has_current_non_person_coverage(record):
        record.non_person_coverage = None
        record.non_person_coverage_signature = None
    if record.media_type not in PEOPLE_MEDIA_TYPES:
        return None
    try:
        if record.media_type == MediaType.VIDEO:
            frames = _video_frames(record, cancelled=cancelled)
        else:
            frames = _image_frames(Path(record.path), max_frames=3)
        metrics = []
        for frame in frames:
            if cancelled and cancelled():
                raise InterruptedError("scan cancelled")
            metrics.append(scorer.frame_metrics(frame))
    except InterruptedError:
        raise
    except Exception:
        return None
    if not metrics:
        return None
    scores, coverage = zip(*metrics, strict=True)
    record.people_score = round(max(scores), 4)
    record.people_score_signature = people_score_signature()
    record.non_person_coverage = sum(coverage) / len(coverage)
    record.non_person_coverage_signature = non_person_coverage_signature()
    return record.people_score


def score_people(
    records: list[FileRecord],
    *,
    workers: int | None = None,
    progress: ProgressCb | None = None,
    cancelled: Callable[[], bool] | None = None,
    require_coverage: bool = False,
) -> list[FileRecord]:
    """Populate both metrics for media missing the requested one."""
    is_current = has_current_non_person_coverage if require_coverage else has_current_people_score
    pending = [
        record
        for record in records
        if record.media_type in PEOPLE_MEDIA_TYPES and not is_current(record)
    ]
    if not pending:
        if progress:
            progress(0, 0)
        return []
    n_workers = resolve_workers(workers, cap=DEFAULT_HUMAN_WORKERS_CAP)
    cv_threads = max(1, (os.cpu_count() or 1) // max(1, n_workers)) if n_workers == 1 else 1
    local = threading.local()
    scorers: list[PeopleScorer] = []
    scorers_lock = threading.Lock()
    # Fail fast (and with a clear message) before any worker starts.
    first = PeopleScorer(cv_threads=cv_threads)
    scorers.append(first)
    claimed = threading.Event()

    def scorer_for_thread() -> PeopleScorer:
        scorer = getattr(local, "scorer", None)
        if scorer is None:
            if not claimed.is_set():
                with scorers_lock:
                    if not claimed.is_set():
                        claimed.set()
                        local.scorer = first
                        return first
            scorer = PeopleScorer(cv_threads=cv_threads)
            with scorers_lock:
                scorers.append(scorer)
            local.scorer = scorer
        return scorer

    map_parallel(
        lambda record: score_record(record, scorer_for_thread(), cancelled=cancelled),
        pending,
        workers=n_workers,
        backend="thread",
        progress=progress,
        progress_every=1,
        cancelled=cancelled,
    )
    return pending


def least_likely_first_key(record: FileRecord) -> tuple:
    """Sort key: lowest people score first; unscored files last, then by path."""
    unscored = record.people_score is None
    return (unscored, record.people_score or 0.0, record.path)
