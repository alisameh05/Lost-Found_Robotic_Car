import threading
import time
from contextlib import contextmanager

import pytest
from gesture_signals import JOIN_TIMEOUT_SECONDS, GestureSignalWorker, signal_for

from backend.app.gestures import Pose, StableGesture

RIGHT_BITS = {0: 0, 1: 0b00010, 2: 0b00110, 3: 0b01110, 4: 0b11110, 5: 0b11111}


def hand(count):
    return Pose("", count, "Right", RIGHT_BITS[count], (320.0, 240.0), 90.0)


NO_HAND = Pose("No hand detected")
TWO_HANDS = Pose("Multiple hands detected")
UNCLEAR = Pose("Unclear hand pose")


def test_direct_signal_mapping_has_no_neutral_gate():
    assert [signal_for(i) for i in ("forward", "backward", "left", "right")] == [1, 2, 3, 4]
    for intent in ("neutral", "invalid", "settling", "emergency"):
        assert signal_for(intent) == 0


def feed(worker, stable, pose, start, frames, step=0.033, seq0=0):
    events = []
    for i in range(frames):
        event = worker.process(stable, pose, start + i * step, seq0 + i + 1)
        if event:
            events.append(event)
    return events


def idle_worker():
    return GestureSignalWorker(lambda: None, lambda: None, None)


@pytest.mark.parametrize("count", [1, 2, 3, 4])
def test_held_finger_count_emits_its_signal_directly(count):
    worker, stable = idle_worker(), StableGesture()
    events = feed(worker, stable, hand(count), 10.0, 6)  # no fist first: direct triggering
    assert [e.signal for e in events] == [count]
    assert worker.status()["signal"] == count
    assert worker.status()["fingers"] == count


def test_stabilizing_pose_stays_stop_until_held():
    worker, stable = idle_worker(), StableGesture()
    assert worker.process(stable, hand(2), 1.0, 1) is None
    assert worker.status()["signal"] == 0 and "stabilizing" in worker.status()["label"]
    assert worker.process(stable, hand(2), 1.06, 2) is None   # 60 ms < 90 ms hold
    assert worker.process(stable, hand(2), 1.10, 3).signal == 2


@pytest.mark.parametrize("pose", [hand(0), hand(5), NO_HAND, TWO_HANDS, UNCLEAR], ids=["fist", "five", "none", "two", "unclear"])
def test_stop_poses_return_signal_zero(pose):
    worker, stable = idle_worker(), StableGesture()
    feed(worker, stable, hand(3), 0.0, 6)
    assert worker.status()["signal"] == 3
    events = feed(worker, stable, pose, 0.2, 4, seq0=6)
    assert events and events[0].signal == 0 and events[0].name == "STOP"
    assert worker.status()["signal"] == 0


def test_changing_direction_passes_through_stop():
    worker, stable = idle_worker(), StableGesture()
    feed(worker, stable, hand(1), 0.0, 5)
    events = feed(worker, stable, hand(4), 0.165, 6, seq0=5)
    assert [e.signal for e in events] == [0, 4]


def test_event_log_ids_wait_and_clear():
    worker, stable = idle_worker(), StableGesture()
    feed(worker, stable, hand(1), 0.0, 5)
    feed(worker, stable, NO_HAND, 0.2, 1, seq0=5)
    events = worker.events_after(0)
    assert [(e.id, e.signal) for e in events] == [(1, 1), (2, 0)]
    assert worker.events_after(1)[0].id == 2
    assert events[0].as_dict()["time"]
    assert worker.wait_events(2, timeout=0.05) == []
    assert worker.clear_events() == 2
    assert worker.events_after(0) == []
    feed(worker, stable, hand(2), 1.0, 5, seq0=10)
    assert [e.id for e in worker.events_after(0)] == [3]


def test_join_timeout_is_at_least_one_and_a_half_seconds():
    assert JOIN_TIMEOUT_SECONDS >= 1.5
    with pytest.raises(ValueError):
        GestureSignalWorker(lambda: None, lambda: None, None, join_timeout=0.2)


# --- threaded worker with fake (in-test) camera and recognizer --------------------------------


class FakeHardware:
    def __init__(self, poses):
        self.poses = list(poses)
        self.index = 0
        self.camera_opens = 0
        self.camera_released = threading.Event()
        self.recognizer_closed = threading.Event()
        self.lock = threading.Lock()
        self.fail_camera = False

    @contextmanager
    def open_camera(self):
        if self.fail_camera:
            raise OSError("Could not open the selected DirectShow camera.")
        self.camera_opens += 1
        self.camera_released.clear()
        try:
            def read():
                time.sleep(0.03)  # ~30 fps, like DirectShow
                return object()

            yield read
        finally:
            time.sleep(0.05)  # DirectShow release() takes a moment
            self.camera_released.set()

    @contextmanager
    def open_recognizer(self):
        self.recognizer_closed.clear()
        try:
            def recognize(_bgr):
                with self.lock:
                    pose = self.poses[min(self.index, len(self.poses) - 1)]
                    self.index += 1
                return pose

            yield recognize
        finally:
            self.recognizer_closed.set()

    def set(self, pose):
        with self.lock:
            self.poses, self.index = [pose], 0


def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_worker_emits_signals_from_live_frames_and_stop_releases_the_camera():
    hw = FakeHardware([hand(1)])
    worker = GestureSignalWorker(hw.open_camera, hw.open_recognizer, lambda bgr, label, limit: label.encode())
    worker.start()
    try:
        assert wait_for(lambda: worker.status()["signal"] == 1)
        assert worker.status()["camera_open"] and worker.status()["recognizer_ready"]
        assert worker.preview() is not None
        hw.set(NO_HAND)
        assert wait_for(lambda: worker.status()["signal"] == 0)
        hw.set(hand(3))
        assert wait_for(lambda: worker.status()["signal"] == 3)
        assert wait_for(lambda: worker.status()["capture_fps"] > 0)
    finally:
        worker.stop()
    assert hw.camera_released.is_set() and hw.recognizer_closed.is_set()
    status = worker.status()
    assert not status["running"] and not status["camera_open"]
    assert status["signal"] == 0
    signals = [e.signal for e in worker.events_after(0)]
    assert signals[:4] == [1, 0, 3, 0]  # the final STOP is emitted on Tab 2 stop
    assert worker.preview() is None

    hw.set(hand(2))
    worker.start()  # restartable after a tab switch
    try:
        assert wait_for(lambda: worker.status()["signal"] == 2)
        assert hw.camera_opens == 2
    finally:
        worker.stop()


def test_stop_waits_for_directshow_release_with_the_long_timeout(monkeypatch):
    hw = FakeHardware([NO_HAND])
    worker = GestureSignalWorker(hw.open_camera, hw.open_recognizer, None)
    joins = []
    original = threading.Thread.join

    def spy(self, timeout=None):
        if self.name.startswith("gesture-"):
            joins.append(timeout)
        return original(self, timeout)

    worker.start()
    assert wait_for(lambda: worker.status()["camera_open"])
    monkeypatch.setattr(threading.Thread, "join", spy)
    worker.stop()
    assert joins and all(t >= 1.5 for t in joins)
    assert hw.camera_released.is_set()


def test_camera_failure_is_reported_and_retried():
    hw = FakeHardware([hand(1)])
    hw.fail_camera = True
    worker = GestureSignalWorker(hw.open_camera, hw.open_recognizer, None)
    worker.start()
    try:
        assert wait_for(lambda: "DirectShow" in (worker.status()["error"] or ""))
        assert worker.status()["signal"] == 0
        hw.fail_camera = False
        assert wait_for(lambda: worker.status()["signal"] == 1)
        assert worker.status()["error"] is None
    finally:
        worker.stop()
