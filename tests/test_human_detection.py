"""Optional offline person-candidate detector tests."""

import sys
import threading
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from dedupe.human_detection import (
    DETECT_MAX_SIDE,
    HUMAN_VIDEO_EXTRACT_CHUNK,
    PHOTON_DETECT_TARGETS,
    YUNET_PRESENCE_SCORE_THRESHOLD,
    _EnsemblePersonDetector,
    _media_person_evidence,
    _OpenCVPersonDetector,
    _person_sample_timestamps,
    _pil_frames,
    create_person_detector,
    find_no_human_files,
    human_detection_signature,
)
from dedupe.models import FileRecord, MediaType
from dedupe.scanner import inventory


def test_detector_signature_pins_recall_settings() -> None:
    signature = human_detection_signature("opencv")
    assert signature.startswith("human-presence-v6-yolox|")
    assert "yolox=" in signature
    assert "yunet=" in signature
    assert "face-confidence=0.35" in signature
    assert "face-flip=1" in signature
    assert "face-tiles=2x2" in signature
    assert "frame-decode=v3" in signature


def test_blank_landscape_is_review_candidate(tmp_path: Path) -> None:
    pytest.importorskip("cv2")
    path = tmp_path / "landscape.jpg"
    Image.new("RGB", (320, 180), (40, 120, 70)).save(path)
    record = inventory([path])[0]

    found = find_no_human_files([record])

    assert found == [record]
    assert record.human_detection_status == "no_person_detected"
    assert record.human_frames_analyzed == 1
    assert record.human_detector == "opencv_yunet_yolox"


def test_opencv_detector_uses_yolox_person_scorer() -> None:
    pytest.importorskip("cv2")
    from dedupe.people_score import PeopleScorer

    detector = create_person_detector("opencv")

    assert detector.backend == "opencv_yunet_yolox"
    assert isinstance(detector.people, PeopleScorer)


def test_opencv_detector_fails_closed_without_yolox_model(
    tmp_path: Path, monkeypatch
) -> None:
    pytest.importorskip("cv2")
    monkeypatch.setattr(
        "dedupe.people_score.PEOPLE_MODEL_PATH", tmp_path / "missing-yolox.onnx"
    )

    with pytest.raises(RuntimeError, match="missing"):
        create_person_detector("opencv")


def test_opencv_detector_fails_closed_without_face_model(
    tmp_path: Path, monkeypatch
) -> None:
    pytest.importorskip("cv2")
    monkeypatch.setattr(
        "dedupe.human_detection.YUNET_MODEL_PATH", tmp_path / "missing.onnx"
    )

    with pytest.raises(RuntimeError, match="refusing to classify"):
        create_person_detector("opencv")


def test_opencv_detector_fails_closed_with_corrupt_face_model(
    tmp_path: Path, monkeypatch
) -> None:
    pytest.importorskip("cv2")
    corrupt = tmp_path / "corrupt.onnx"
    corrupt.write_bytes(b"not an ONNX model")
    monkeypatch.setattr("dedupe.human_detection.YUNET_MODEL_PATH", corrupt)

    with pytest.raises(RuntimeError, match="integrity check"):
        create_person_detector("opencv")


def test_opencv_detector_short_circuits_full_body_pass_after_face_hit() -> None:
    class FakeFace:
        def setInputSize(self, _size):
            return None

        def detect(self, _frame):
            face = np.zeros((1, 15), dtype=np.float32)
            face[0, -1] = 0.92
            return 1, face

    class FailingPeopleScorer:
        def score_rgb(self, *_args, **_kwargs):
            raise AssertionError("YOLOX should not run after a YuNet face hit")

    class FakeCV2:
        COLOR_RGB2BGR = 1
        INTER_AREA = 2

        @staticmethod
        def cvtColor(frame, _code):
            return frame

        @staticmethod
        def resize(frame, _size, interpolation=None):
            return frame

    detector = _OpenCVPersonDetector.__new__(_OpenCVPersonDetector)
    detector.cv2 = FakeCV2()
    detector.confidence = 0.25
    detector.face = FakeFace()
    detector.people = FailingPeopleScorer()
    detector.backend = "opencv_yunet_yolox"

    assert detector.score(np.zeros((240, 320, 3), dtype=np.uint8)) == pytest.approx(
        0.92
    )


def test_opencv_presence_keeps_mid_confidence_faces() -> None:
    class MidConfidenceFace:
        def setInputSize(self, _size):
            return None

        def detect(self, _frame):
            face = np.zeros((1, 15), dtype=np.float32)
            face[0, -1] = 0.40
            return 1, face

    class FakeCV2:
        COLOR_RGB2BGR = 1
        INTER_AREA = 2

        @staticmethod
        def cvtColor(frame, _code):
            return frame

        @staticmethod
        def resize(frame, _size, interpolation=None):
            return frame

        @staticmethod
        def flip(frame, _code):
            raise AssertionError("a presence-threshold face must not need a flip pass")

    detector = _OpenCVPersonDetector.__new__(_OpenCVPersonDetector)
    detector.cv2 = FakeCV2()
    detector.confidence = 0.25
    detector.face = MidConfidenceFace()
    detector.people = None
    detector.backend = "opencv_yunet_yolox"

    assert 0.40 >= YUNET_PRESENCE_SCORE_THRESHOLD
    assert detector.score(np.zeros((240, 320, 3), dtype=np.uint8)) == pytest.approx(0.40)


def test_opencv_face_flip_fallback_keeps_mirrored_faces() -> None:
    class FlipOnlyFace:
        def setInputSize(self, _size):
            return None

        def detect(self, frame):
            if frame is not None and frame[0, 0, 0] == 9:
                face = np.zeros((1, 15), dtype=np.float32)
                face[0, -1] = 0.80
                return 1, face
            return 1, None

    class FakeCV2:
        COLOR_RGB2BGR = 1
        INTER_AREA = 2

        @staticmethod
        def cvtColor(frame, _code):
            return frame

        @staticmethod
        def resize(frame, _size, interpolation=None):
            return frame

        @staticmethod
        def flip(frame, _code):
            mirrored = frame.copy()
            mirrored[:] = 9
            return mirrored

    detector = _OpenCVPersonDetector.__new__(_OpenCVPersonDetector)
    detector.cv2 = FakeCV2()
    detector.confidence = 0.25
    detector.face = FlipOnlyFace()
    detector.people = None
    detector.backend = "opencv_yunet_yolox"

    assert detector.score(np.zeros((240, 320, 3), dtype=np.uint8)) == pytest.approx(0.80)


def _ppm_bytes() -> bytes:
    image = Image.new("RGB", (64, 36), "white")
    encoded = BytesIO()
    image.save(encoded, format="PPM")
    return encoded.getvalue()


def _stub_batched_video_frames(monkeypatch, calls: list[list[float]]) -> None:
    """Fake the chunked extractor; each call yields one PPM per timestamp."""

    def fake_batched(_path, timestamps, **_kwargs):
        calls.append(list(timestamps))
        return [_ppm_bytes() for _ in timestamps]

    monkeypatch.setattr("dedupe.human_detection.ffmpeg_available", lambda: True)
    monkeypatch.setattr(
        "dedupe.human_detection._extract_seek_frames_ppm", fake_batched
    )


def test_video_person_detection_seeks_and_stops_after_positive(
    tmp_path: Path, monkeypatch
) -> None:
    record = FileRecord(
        path=str(tmp_path / "video.mp4"),
        size=1,
        mtime=1.0,
        media_type=MediaType.VIDEO,
        extension=".mp4",
    )
    chunks: list[list[float]] = []

    class FakeDetector:
        backend = "test"

        def __init__(self):
            self.scored = 0

        def score(self, _frame):
            self.scored += 1
            return 0.8 if self.scored == 2 else 0.0

        def close(self):
            return None

    def fail_per_frame(*_args, **_kwargs):
        raise AssertionError("per-seek fallback must not run after a full chunk")

    _stub_batched_video_frames(monkeypatch, chunks)
    monkeypatch.setattr("dedupe.human_detection.probe_video", lambda _path: (30.0, 640, 360))
    monkeypatch.setattr("dedupe.human_detection._extract_seek_frame_ppm", fail_per_frame)

    assert _media_person_evidence(record, FakeDetector()) == (True, 2, 0.8)
    # One ffmpeg process decoded the first chunk; the positive frame stopped
    # all later chunks.
    assert len(chunks) == 1
    assert len(chunks[0]) == HUMAN_VIDEO_EXTRACT_CHUNK
    assert (record.duration, record.width, record.height) == (30.0, 640, 360)


def test_video_person_detection_uses_chunked_extraction_and_scans_all(
    tmp_path: Path, monkeypatch
) -> None:
    record = FileRecord(
        path=str(tmp_path / "video.mp4"),
        size=1,
        mtime=1.0,
        media_type=MediaType.VIDEO,
        extension=".mp4",
        duration=60.0,
    )
    chunks: list[list[float]] = []

    class NegativeDetector:
        backend = "test"

        def score(self, _frame):
            return 0.0

        def close(self):
            return None

    _stub_batched_video_frames(monkeypatch, chunks)
    monkeypatch.setattr(
        "dedupe.human_detection._extract_seek_frame_ppm",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("per-seek fallback must not run after a full chunk")
        ),
    )

    assert _media_person_evidence(record, NegativeDetector()) == (False, 16, 0.0)
    # 16 frames in chunks of 4 → 4 ffmpeg processes instead of 16.
    assert len(chunks) == -(-16 // HUMAN_VIDEO_EXTRACT_CHUNK)
    assert [len(chunk) for chunk in chunks] == [4, 4, 4, 4]


def test_video_person_detection_stops_after_positive_chunk(
    tmp_path: Path, monkeypatch
) -> None:
    record = FileRecord(
        path=str(tmp_path / "video.mp4"),
        size=1,
        mtime=1.0,
        media_type=MediaType.VIDEO,
        extension=".mp4",
        duration=60.0,
    )
    chunks: list[list[float]] = []

    class PositiveOnFifthFrame:
        backend = "test"

        def __init__(self):
            self.scored = 0

        def score(self, _frame):
            self.scored += 1
            return 0.9 if self.scored == 5 else 0.0

        def close(self):
            return None

    _stub_batched_video_frames(monkeypatch, chunks)

    detector = PositiveOnFifthFrame()
    assert _media_person_evidence(record, detector) == (True, 5, 0.9)
    # The first frame of chunk 2 was positive; chunks 3 and 4 never decoded.
    assert len(chunks) == 2


def test_video_person_detection_falls_back_to_per_seek_when_chunk_fails(
    tmp_path: Path, monkeypatch
) -> None:
    record = FileRecord(
        path=str(tmp_path / "video.mp4"),
        size=1,
        mtime=1.0,
        media_type=MediaType.VIDEO,
        extension=".mp4",
        duration=60.0,
    )
    seek_calls: list[float] = []

    class NegativeDetector:
        backend = "test"

        def score(self, _frame):
            return 0.0

        def close(self):
            return None

    monkeypatch.setattr("dedupe.human_detection.ffmpeg_available", lambda: True)
    monkeypatch.setattr(
        "dedupe.human_detection._extract_seek_frames_ppm",
        lambda *_args, **_kwargs: [],
    )

    def fake_seek(_path, timestamp, **_kwargs):
        seek_calls.append(timestamp)
        return _ppm_bytes()

    monkeypatch.setattr("dedupe.human_detection._extract_seek_frame_ppm", fake_seek)

    assert _media_person_evidence(record, NegativeDetector()) == (False, 16, 0.0)
    assert len(seek_calls) == 16


def test_video_person_detection_fails_closed_on_incomplete_seek(
    tmp_path: Path, monkeypatch
) -> None:
    record = FileRecord(
        path=str(tmp_path / "broken.mp4"),
        size=1,
        mtime=1.0,
        media_type=MediaType.VIDEO,
        extension=".mp4",
        duration=10.0,
    )

    class FakeDetector:
        backend = "test"

        def score(self, _frame):
            raise AssertionError("an incomplete frame must not be scored")

        def close(self):
            return None

    monkeypatch.setattr("dedupe.human_detection.ffmpeg_available", lambda: True)
    monkeypatch.setattr(
        "dedupe.human_detection._extract_seek_frames_ppm",
        lambda *_args, **_kwargs: [],
    )
    monkeypatch.setattr(
        "dedupe.human_detection._extract_seek_frame_ppm", lambda *_args, **_kwargs: None
    )

    assert _media_person_evidence(record, FakeDetector()) == (None, 0, 0.0)


def test_video_person_samples_prioritize_middle_then_endpoints() -> None:
    timestamps = _person_sample_timestamps(60.0)

    assert timestamps[:3] == [30.0, 0.0, 56.25]
    assert sorted(timestamps) == [index * 3.75 for index in range(16)]


def test_cached_person_decisions_skip_detector_and_keep_only_non_human(
    tmp_path: Path, monkeypatch
) -> None:
    signature = human_detection_signature("opencv")
    human_path = tmp_path / "human.jpg"
    landscape_path = tmp_path / "landscape.jpg"
    Image.new("RGB", (40, 40), "white").save(human_path)
    Image.new("RGB", (40, 40), "green").save(landscape_path)
    human, landscape = inventory([human_path, landscape_path])
    human.human_detection_status = "person_detected"
    human.human_detection_signature = signature
    landscape.human_detection_status = "no_person_detected"
    landscape.human_detection_signature = signature

    def fail_if_created(*_args, **_kwargs):
        raise AssertionError("cached files must not create or run the detector")

    monkeypatch.setattr(
        "dedupe.human_detection.create_person_detector", fail_if_created
    )

    assert find_no_human_files([human, landscape]) == [landscape]


def test_detector_signature_change_forces_reanalysis(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "photo.jpg"
    Image.new("RGB", (40, 40), "white").save(path)
    record = inventory([path])[0]
    record.human_detection_status = "person_detected"
    record.human_detection_signature = "old-detector"
    calls = 0

    class FakeDetector:
        backend = "opencv-test"

        def score(self, _frame):
            nonlocal calls
            calls += 1
            return 0.0

        def close(self):
            return None

    monkeypatch.setattr(
        "dedupe.human_detection.create_person_detector",
        lambda *_args, **_kwargs: FakeDetector(),
    )

    assert find_no_human_files([record]) == [record]
    assert calls == 1
    assert record.human_detection_status == "no_person_detected"
    assert record.human_detection_signature == human_detection_signature("opencv")


def test_opencv_person_detection_uses_thread_local_workers(
    tmp_path: Path, monkeypatch
) -> None:
    records = []
    for index in range(4):
        path = tmp_path / f"image-{index}.jpg"
        Image.new("RGB", (40, 40), "green").save(path)
        records.extend(inventory([path]))

    barrier = threading.Barrier(2)
    created: list[int] = []
    closed: list[int] = []
    owner_threads: set[int] = set()
    lock = threading.Lock()

    class FakeDetector:
        backend = "opencv-test"

        def __init__(self):
            with lock:
                created.append(id(self))

        def score(self, _frame):
            with lock:
                owner_threads.add(threading.get_ident())
            barrier.wait(timeout=2)
            return 0.0

        def close(self):
            with lock:
                closed.append(id(self))

    monkeypatch.setattr(
        "dedupe.human_detection.create_person_detector",
        lambda *_args, **_kwargs: FakeDetector(),
    )

    found = find_no_human_files(records, backend="opencv", workers=2)

    assert found == records
    assert len(owner_threads) == 2
    assert len(created) == 2
    assert set(closed) == set(created)


def test_manual_human_confirmation_skips_every_detector_version(
    tmp_path: Path, monkeypatch
) -> None:
    path = tmp_path / "photo.jpg"
    Image.new("RGB", (40, 40), "white").save(path)
    record = inventory([path])[0]
    record.human_detection_status = "person_confirmed"
    record.human_detector = "manual_review"
    record.human_detection_signature = None

    def fail_if_created(*_args, **_kwargs):
        raise AssertionError("manually confirmed files must not run the detector")

    monkeypatch.setattr(
        "dedupe.human_detection.create_person_detector", fail_if_created
    )

    assert find_no_human_files([record], backend="photon") == []


def test_confirm_with_faces_flag_controls_yunet_second_opinion(
    tmp_path: Path, monkeypatch
) -> None:
    """confirm_with_faces=False skips the Photon second-opinion face pass.

    Callers set it when a full face count runs in the same scan, so the same
    files are not analyzed for faces twice.
    """
    path = tmp_path / "landscape.jpg"
    Image.new("RGB", (40, 40), "white").save(path)
    record = inventory([path])[0]
    record.human_detection_status = "no_person_detected"
    record.human_detection_signature = human_detection_signature(
        "photon", photon_model="test-model"
    )

    def fail_if_created(*_args, **_kwargs):
        raise AssertionError("cached decision must not run the detector")

    monkeypatch.setattr(
        "dedupe.human_detection.create_person_detector", fail_if_created
    )
    calls: list[tuple[list, dict]] = []
    monkeypatch.setattr(
        "dedupe.face_detection.protect_no_person_candidates",
        lambda records, **kwargs: calls.append((list(records), kwargs)),
    )

    found = find_no_human_files(
        [record],
        backend="photon",
        photon_model="test-model",
        confirm_with_faces=False,
    )
    assert calls == []
    assert found == [record]

    def cancelled() -> bool:
        return False

    def progress(*_args) -> None:
        return None

    found = find_no_human_files(
        [record],
        backend="photon",
        photon_model="test-model",
        workers=3,
        progress=progress,
        cancelled=cancelled,
    )
    assert len(calls) == 1
    assert calls[0][0] == [record]
    assert calls[0][1] == {"workers": 3, "progress": progress, "cancelled": cancelled}
    assert found == [record]


def test_photon_detector_loads_local_model_and_checks_person_then_face(monkeypatch) -> None:
    calls: dict = {"targets": []}

    class FakeModel:
        def detect(self, _image, target):
            calls["targets"].append(target)
            return {"objects": [{"x_min": 0.1}] if target == "face" else []}

    def fake_vl(**kwargs):
        calls["init"] = kwargs
        return FakeModel()

    monkeypatch.setitem(sys.modules, "moondream", SimpleNamespace(vl=fake_vl))
    detector = create_person_detector("photon", photon_model="test-model")

    assert detector.score(np.zeros((24, 24, 3), dtype=np.uint8)) == 1.0
    assert calls["init"] == {"local": True, "model": "test-model"}
    assert calls["targets"] == list(PHOTON_DETECT_TARGETS)
    assert detector.backend == "photon:test-model"


def test_photon_queries_woman_before_generic_person(monkeypatch) -> None:
    calls: dict = {"targets": []}

    class FakeModel:
        def detect(self, _image, target):
            calls["targets"].append(target)
            return {"objects": [{"x_min": 0.2}] if target == "woman" else []}

    monkeypatch.setitem(sys.modules, "moondream", SimpleNamespace(vl=lambda **_k: FakeModel()))
    detector = create_person_detector("photon", photon_model="test-model")

    assert detector.score(np.zeros((24, 24, 3), dtype=np.uint8)) == 1.0
    assert calls["targets"] == ["woman"]


def test_find_no_human_files_drops_counted_female_faces(tmp_path: Path, monkeypatch) -> None:
    from dedupe.face_detection import face_detection_signature

    signature = human_detection_signature("opencv")
    path = tmp_path / "woman.jpg"
    Image.new("RGB", (40, 40), "white").save(path)
    record = inventory([path])[0]
    record.human_detection_status = "no_person_detected"
    record.human_detection_signature = signature
    record.face_count = 1
    record.female_face_count = 1
    record.face_detection_signature = face_detection_signature()

    monkeypatch.setattr(
        "dedupe.human_detection.create_person_detector",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("cached files must not create the detector")
        ),
    )

    assert find_no_human_files([record]) == []


def test_ensemble_short_circuits_photon_after_opencv_positive() -> None:
    class FakeDetector:
        def __init__(self, backend, score):
            self.backend = backend
            self.value = score
            self.calls = 0

        def score(self, _frame):
            self.calls += 1
            return self.value

        def close(self):
            return None

    opencv = FakeDetector("opencv", 0.75)
    photon = FakeDetector("photon", 1.0)
    detector = _EnsemblePersonDetector(
        0.25,
        "unused",
        opencv=opencv,
        photon=photon,
    )

    assert detector.score(np.zeros((8, 8, 3), dtype=np.uint8)) == 0.75
    assert opencv.calls == 1
    assert photon.calls == 0


def test_pil_frames_uses_draft_mode_for_jpeg(tmp_path: Path, monkeypatch) -> None:
    from PIL import JpegImagePlugin

    path = tmp_path / "photo.jpg"
    Image.new("RGB", (1200, 900), "white").save(path)
    draft_calls: list[tuple[str, tuple[int, int]]] = []
    original_draft = JpegImagePlugin.JpegImageFile.draft

    def spy_draft(self, mode, size):
        draft_calls.append((mode, size))
        return original_draft(self, mode, size)

    monkeypatch.setattr(JpegImagePlugin.JpegImageFile, "draft", spy_draft)

    frames = list(_pil_frames(path))

    assert draft_calls == [("RGB", (DETECT_MAX_SIDE, DETECT_MAX_SIDE))]
    assert len(frames) == 1
    # 1200×900 fit into DETECT_MAX_SIDE by the existing thumbnail step.
    assert frames[0].shape == (720, 960, 3)


def test_pil_frames_applies_exif_orientation_after_draft(tmp_path: Path) -> None:
    path = tmp_path / "rotated.jpg"
    image = Image.new("RGB", (200, 100), "white")
    exif = image.getexif()
    exif[0x0112] = 6  # Orientation: stored rotated, swap width/height on view
    image.save(path, exif=exif)

    frames = list(_pil_frames(path))

    assert len(frames) == 1
    assert frames[0].shape == (200, 100, 3)


class _PhotonFakeDetector:
    backend = "photon:test"

    def score(self, _frame):
        return 0.0

    def close(self):
        return None


def test_photon_first_use_announces_the_download_then_marks_ready(
    tmp_path: Path, monkeypatch
) -> None:
    import dedupe.human_detection as hd

    monkeypatch.setattr(hd, "_photon_ready_path", lambda: tmp_path / "photon-ready.json")
    monkeypatch.setattr(
        hd, "create_person_detector", lambda *_args, **_kwargs: _PhotonFakeDetector()
    )
    path = tmp_path / "photo.jpg"
    Image.new("RGB", (40, 40), "white").save(path)
    record = inventory([path])[0]

    assert hd.photon_model_ready(hd.DEFAULT_PHOTON_MODEL) is False
    messages: list[tuple] = []
    result = find_no_human_files(
        [record], backend="photon", progress=lambda *args: messages.append(args)
    )

    assert result == [record]
    announced = [m for m in messages if len(m) > 3 and m[3] and "10 GB" in m[3]]
    assert announced, messages
    assert hd.photon_model_ready(hd.DEFAULT_PHOTON_MODEL) is True

    # With the marker written, a later scan does not narrate a download.
    messages.clear()
    fresh = inventory([path])[0]
    find_no_human_files(
        [fresh], backend="photon", progress=lambda *args: messages.append(args)
    )
    assert not [m for m in messages if len(m) > 3 and m[3] and "10 GB" in m[3]]


def test_photon_ready_marker_tolerates_a_corrupt_file(tmp_path: Path, monkeypatch) -> None:
    import dedupe.human_detection as hd

    marker = tmp_path / "photon-ready.json"
    marker.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(hd, "_photon_ready_path", lambda: marker)
    assert hd.photon_model_ready(hd.DEFAULT_PHOTON_MODEL) is False


def test_opencv_backend_never_narrates_a_photon_download(
    tmp_path: Path, monkeypatch
) -> None:
    import dedupe.human_detection as hd

    monkeypatch.setattr(hd, "_photon_ready_path", lambda: tmp_path / "photon-ready.json")
    monkeypatch.setattr(
        hd, "create_person_detector", lambda *_args, **_kwargs: _PhotonFakeDetector()
    )
    path = tmp_path / "photo.jpg"
    Image.new("RGB", (40, 40), "white").save(path)
    record = inventory([path])[0]
    messages: list[tuple] = []

    find_no_human_files(
        [record], backend="opencv", workers=1, progress=lambda *args: messages.append(args)
    )

    assert not [m for m in messages if len(m) > 3 and m[3]]
    assert hd.photon_model_ready(hd.DEFAULT_PHOTON_MODEL) is False


@pytest.mark.parametrize("subject_size", [64, 96])
def test_distant_face_is_not_a_non_human_candidate(tmp_path: Path, subject_size: int) -> None:
    """Real YuNet regression: downsampling before tiling erased these faces."""
    pytest.importorskip("cv2")
    source_path = Path(__file__).parent / "fixtures" / "astronaut.png"
    with Image.open(source_path) as source:
        canvas = Image.new("RGB", (1920, 1280), (40, 120, 70))
        canvas.paste(source.resize((subject_size, subject_size)), (1150, 730))
    path = tmp_path / "distant.png"
    canvas.save(path)
    record = inventory([path])[0]

    assert find_no_human_files([record], workers=1) == []
    assert record.human_detection_status == "person_detected"


def test_human_animation_checks_frames_between_first_middle_and_last(tmp_path: Path) -> None:
    frames = [Image.new("RGB", (64, 64), (0, index, 0)) for index in range(9)]
    frames[2] = Image.new("RGB", (64, 64), "red")
    path = tmp_path / "brief-person.gif"
    frames[0].save(path, save_all=True, append_images=frames[1:], duration=100)
    record = inventory([path])[0]

    class RedFrameDetector:
        backend = "test"

        def score(self, frame):
            return 1.0 if frame[0, 0, 0] > 200 else 0.0

    assert _media_person_evidence(record, RedFrameDetector()) == (True, 3, 1.0)


def test_old_no_person_decision_is_reanalyzed(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "photo.png"
    Image.new("RGB", (64, 64), "green").save(path)
    record = inventory([path])[0]
    record.human_detection_status = "no_person_detected"
    record.human_detection_signature = "human-presence-v4-recall|opencv|frame-decode=v2"

    class PositiveDetector:
        backend = "test"

        def score(self, frame):
            return 1.0

        def close(self):
            pass

    monkeypatch.setattr(
        "dedupe.human_detection.create_person_detector", lambda *_a, **_kw: PositiveDetector()
    )
    assert find_no_human_files([record], workers=1) == []
    assert record.human_detection_signature == human_detection_signature()
    assert record.human_detection_status == "person_detected"


def test_ensemble_parallelizes_opencv_prepass_and_skips_photon_for_positives(
    tmp_path: Path, monkeypatch
) -> None:
    import dedupe.human_detection as hd

    monkeypatch.setattr(hd, "_photon_ready_path", lambda: tmp_path / "photon-ready.json")
    pos_path = tmp_path / "person.jpg"
    neg_path = tmp_path / "landscape.jpg"
    Image.new("RGB", (40, 40), "white").save(pos_path)
    Image.new("RGB", (40, 40), "black").save(neg_path)
    pos, neg = inventory([pos_path, neg_path])

    photon_seen: list[int] = []
    opencv_threads: set[int] = set()
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    class FakeOpenCV:
        backend = "opencv_yunet_yolox"

        def score(self, frame):
            with lock:
                opencv_threads.add(threading.get_ident())
            barrier.wait(timeout=2)
            return 0.9 if float(frame.mean()) > 127 else 0.0

        def close(self):
            return None

    class FakePhoton:
        backend = "photon:test-model"

        def score(self, frame):
            photon_seen.append(int(frame.mean()))
            return 0.0

        def close(self):
            return None

    def fake_create(backend="opencv", **_kwargs):
        if backend == "opencv":
            return FakeOpenCV()
        if backend == "photon":
            return FakePhoton()
        raise AssertionError(f"unexpected backend {backend}")

    monkeypatch.setattr(hd, "create_person_detector", fake_create)
    progress_updates: list[tuple] = []

    found = find_no_human_files(
        [pos, neg],
        backend="ensemble",
        photon_model="test-model",
        workers=2,
        confirm_with_faces=False,
        progress=lambda *args: progress_updates.append(args),
    )

    assert found == [neg]
    assert pos.human_detection_status == "person_detected"
    assert pos.human_detector == "ensemble:opencv_yunet_yolox"
    assert neg.human_detection_status == "no_person_detected"
    assert neg.human_detector == "ensemble:opencv_yunet_yolox+photon:test-model"
    assert len(opencv_threads) == 2
    assert len(photon_seen) == 1
    assert progress_updates[-1][:3] == ("human-detection", 2, 2)


def test_opencv_detector_uses_yolox_on_body_without_face() -> None:
    pytest.importorskip("cv2")
    detector = create_person_detector("opencv")
    # Even if face detection finds nothing, YOLOX detects the astronaut body.
    detector._face_score = lambda _frame: 0.0  # type: ignore[method-assign]
    with Image.open(Path(__file__).parent / "fixtures" / "astronaut.png") as image:
        frame = np.asarray(image.convert("RGB"))
    assert detector.score(frame) > 0.5


def test_onnx_sha256_verified_once_per_process(monkeypatch) -> None:
    import hashlib

    pytest.importorskip("cv2")
    from dedupe.people_score import _cached_file_sha256

    _cached_file_sha256.cache_clear()
    digests = 0
    real_digest = hashlib.file_digest

    def spy_digest(fileobj, algorithm):
        nonlocal digests
        digests += 1
        return real_digest(fileobj, algorithm)

    monkeypatch.setattr(hashlib, "file_digest", spy_digest)
    create_person_detector("opencv")
    create_person_detector("opencv")
    # Once for YuNet + once for YOLOX across both detector creations.
    assert digests == 2


def test_video_person_detection_cancels_and_bails_on_timeout(
    tmp_path: Path, monkeypatch
) -> None:
    import subprocess

    record = FileRecord(
        path=str(tmp_path / "slow.mp4"),
        size=1,
        mtime=1.0,
        media_type=MediaType.VIDEO,
        extension=".mp4",
        duration=60.0,
    )

    class DummyDetector:
        backend = "test"

        def score(self, _frame):
            return 0.0

        def close(self):
            return None

    monkeypatch.setattr("dedupe.human_detection.ffmpeg_available", lambda: True)
    monkeypatch.setattr("dedupe.human_detection._extract_seek_frames_ppm", lambda *_a, **_kw: [])

    seek_calls = 0

    def timeout_seek(*_a, **_kw):
        nonlocal seek_calls
        seek_calls += 1
        raise subprocess.TimeoutExpired(["ffmpeg"], 60)

    monkeypatch.setattr("dedupe.human_detection._extract_seek_frame_ppm", timeout_seek)
    assert _media_person_evidence(record, DummyDetector()) == (None, 0, 0.0)
    assert seek_calls == 1

    with pytest.raises(InterruptedError, match="scan cancelled"):
        _media_person_evidence(record, DummyDetector(), cancelled=lambda: True)


def test_video_face_detection_cancels_and_aborts_on_timeout(
    tmp_path: Path, monkeypatch
) -> None:
    import subprocess

    from dedupe import face_detection as fd

    record = FileRecord(
        path=str(tmp_path / "slow.mp4"),
        size=1,
        mtime=1.0,
        media_type=MediaType.VIDEO,
        extension=".mp4",
        duration=60.0,
    )

    class DummyCounter:
        backend = "test"

        def analyze_frame(self, _frame):
            return (0, 0, 0)

    monkeypatch.setattr(fd, "ffmpeg_available", lambda: True)
    monkeypatch.setattr(fd, "_extract_seek_frames_ppm", lambda *_a, **_kw: [])

    seek_calls = 0

    def timeout_seek(*_a, **_kw):
        nonlocal seek_calls
        seek_calls += 1
        raise subprocess.TimeoutExpired(["ffmpeg"], 60)

    monkeypatch.setattr(fd, "_extract_seek_frame_ppm", timeout_seek)
    assert fd.analyze_face_count(record, DummyCounter()) is None
    assert seek_calls == 1
    assert record.error and "timed out" in record.error

    with pytest.raises(InterruptedError, match="scan cancelled"):
        fd.analyze_face_count(record, DummyCounter(), cancelled=lambda: True)


def test_opencv_cascade_short_circuits_flip_and_tiles_on_body_hit() -> None:
    """A YOLOX body hit after upright YuNet misses skips mirrored and tiled face passes."""

    class EmptyFace:
        def setInputSize(self, _size):
            return None

        def detect(self, _frame):
            return 1, None

    class PositivePeopleScorer:
        def score_rgb(self, _frame):
            return 0.87

    class FakeCV2:
        COLOR_RGB2BGR = 1
        INTER_AREA = 2

        @staticmethod
        def cvtColor(frame, _code):
            return frame

        @staticmethod
        def resize(frame, _size, interpolation=None):
            return frame

        @staticmethod
        def flip(_frame, _code):
            raise AssertionError("flip pass must not run after YOLOX body hit")

    detector = _OpenCVPersonDetector.__new__(_OpenCVPersonDetector)
    detector.cv2 = FakeCV2()
    detector.confidence = 0.25
    detector.face = EmptyFace()
    detector.people = PositivePeopleScorer()
    detector.backend = "opencv_yunet_yolox"

    assert detector.score(np.zeros((240, 320, 3), dtype=np.uint8)) == pytest.approx(0.87)
