from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image
from target_search import (
    CANDIDATE,
    FOUND,
    IDLE,
    PAUSED,
    SEARCHING,
    DetectionRunner,
    SearchController,
    iou,
)


def frame_jpeg() -> bytes:
    out = BytesIO()
    Image.new("RGB", (64, 48), (10, 20, 30)).save(out, format="JPEG")
    return out.getvalue()


JPEG = frame_jpeg()


def det(x1=10, y1=10, x2=30, y2=30, score=0.9):
    return {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "score": score}


def make(**kw):
    halts: list[str] = []
    c = SearchController(match_conf=0.5, consecutive=3, suppress_clear_frames=3, on_halt=halts.append, **kw)
    return c, halts


def feed(c, dets, n=1):
    last = None
    for _ in range(n):
        last = c.observe(dets, JPEG, 64, 48)
    return last


def test_iou():
    assert iou((0, 0, 10, 10), (0, 0, 10, 10)) == 1.0
    assert iou((0, 0, 10, 10), (20, 20, 30, 30)) == 0.0


def test_ignores_frames_unless_searching():
    c, _ = make()
    assert c.state == IDLE
    assert feed(c, [det()], 5) is None
    assert c.state == IDLE


def test_driving_allowed_only_while_searching():
    c, _ = make()
    assert not c.driving_allowed()
    c.start()
    assert c.driving_allowed()
    c.pause()
    assert not c.driving_allowed()
    c.resume()
    assert c.driving_allowed()
    c.stop()
    assert not c.driving_allowed()


def test_needs_consecutive_frames_over_threshold():
    c, halts = make()
    c.start()
    assert feed(c, [det(score=0.9)], 2) is None
    assert c.state == SEARCHING
    cand = feed(c, [det(score=0.9)])
    assert cand is not None and c.state == CANDIDATE
    assert halts == ["Candidate"]
    assert not c.driving_allowed()


def test_low_score_or_gap_resets_the_streak():
    c, _ = make()
    c.start()
    feed(c, [det(score=0.9)], 2)
    feed(c, [det(score=0.2)])  # below match_conf
    assert feed(c, [det(score=0.9)], 2) is None
    assert c.state == SEARCHING


def test_streak_requires_the_same_object():
    c, _ = make()
    c.start()
    feed(c, [det(10, 10, 30, 30)], 2)
    assert feed(c, [det(100, 100, 120, 120)]) is None  # a different place restarts the streak
    assert c.state == SEARCHING


def test_confirm_sets_found_and_keeps_evidence():
    c, halts = make(label="wallet")
    c.start()
    feed(c, [det()], 3)
    assert c.evidence() and c.evidence().startswith(b"\xff\xd8")
    assert c.confirm()
    assert c.state == FOUND
    assert c.evidence() is not None
    assert halts[-1] == "Found"
    assert not c.confirm()


def test_reject_resumes_and_suppresses_the_same_candidate():
    c, halts = make()
    c.start()
    feed(c, [det()], 3)
    assert c.reject()
    assert c.state == SEARCHING
    assert halts[-1] == "CandidateRejected"
    # still in view: never raised again
    assert feed(c, [det()], 10) is None
    assert c.state == SEARCHING
    # a different object is still raised
    assert feed(c, [det(100, 5, 120, 25)], 3) is not None


def test_suppression_clears_after_candidate_leaves_view():
    c, _ = make()
    c.start()
    feed(c, [det()], 3)
    c.reject()
    feed(c, [], 3)  # out of view for suppress_clear_frames
    assert feed(c, [det()], 3) is not None


def test_reject_and_confirm_only_from_candidate():
    c, _ = make()
    c.start()
    assert not c.confirm()
    assert not c.reject()


def test_emergency_stop_pauses_and_always_halts():
    c, halts = make()
    c.start()
    c.emergency_stop()
    assert c.state == PAUSED
    assert halts == ["EmergencyStop"]
    c.emergency_stop()  # idempotent and always revokes
    assert halts == ["EmergencyStop", "EmergencyStop"]


def test_pause_halts_and_resume_does_not():
    c, halts = make()
    c.start()
    assert c.pause()
    assert halts == ["Paused"]
    assert c.resume()
    assert halts == ["Paused"]
    assert not c.resume()


def test_start_is_refused_while_a_candidate_is_pending():
    c, _ = make()
    c.start()
    feed(c, [det()], 3)
    assert not c.start()


def test_stop_halts_and_clears_candidate():
    c, halts = make()
    c.start()
    feed(c, [det()], 3)
    c.stop()
    assert c.state == IDLE and c.candidate() is None
    assert halts[-1] == "SearchStopped"


class FakeEngine:
    def __init__(self, dets):
        self.prompt_set = True
        self.dets = dets
        self.calls = 0

    def detect(self, *, frame_bgr, width, height, conf):
        self.calls += 1
        return {"detections": self.dets, "latency_ms": 1.0}


class FakeCamera:
    def __init__(self):
        self.frame = None

    def latest(self):
        return self.frame


def test_detection_runner_scans_each_new_frame_once_and_only_while_searching():
    c, _ = make()
    engine, camera = FakeEngine([det()]), FakeCamera()
    runner = DetectionRunner(engine, camera, c, lambda jpeg: (object(), 64, 48))
    camera.frame = SimpleNamespace(seq=1, jpeg=JPEG)
    assert not runner.step()  # idle: no scanning
    c.start()
    assert runner.step() and engine.calls == 1
    assert not runner.step()  # same frame
    for seq in (2, 3):
        camera.frame = SimpleNamespace(seq=seq, jpeg=JPEG)
        runner.step()
    assert c.state == CANDIDATE
    camera.frame = SimpleNamespace(seq=4, jpeg=JPEG)
    assert not runner.step()  # a candidate pauses scanning until reviewed
    assert runner.status()["last"]["detections"]


def test_detection_runner_survives_detector_errors():
    c, _ = make()
    c.start()

    class Boom(FakeEngine):
        def detect(self, **kw):
            raise RuntimeError("cuda out of memory")

    runner = DetectionRunner(Boom([]), FakeCamera(), c, lambda j: (object(), 1, 1))
    runner._camera.frame = SimpleNamespace(seq=1, jpeg=JPEG)
    assert not runner.step()
    assert "cuda out of memory" in runner.status()["error"]
    assert c.state == SEARCHING


def test_detection_runner_needs_a_prompt():
    c, _ = make()
    c.start()
    engine = FakeEngine([det()])
    engine.prompt_set = False
    camera = FakeCamera()
    camera.frame = SimpleNamespace(seq=1, jpeg=JPEG)
    assert not DetectionRunner(engine, camera, c, lambda j: (object(), 1, 1)).step()
    assert engine.calls == 0


@pytest.mark.parametrize("n", [1, 2])
def test_consecutive_option_is_honoured(n):
    c = SearchController(match_conf=0.5, consecutive=n)
    c.start()
    assert (feed(c, [det()], n) is not None) and c.state == CANDIDATE


def test_start_is_a_no_op_while_already_searching_and_keeps_reject_suppression():
    c, _ = make()
    c.start()
    feed(c, [det()], 3)
    assert c.reject()
    assert not c.start()  # a stray second Start must not wipe the rejection
    assert feed(c, [det()], 10) is None  # the rejected object is still suppressed
    assert c.snapshot()["rejected"] == 1
