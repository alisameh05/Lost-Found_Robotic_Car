from gesture_drive import DriveGate, GestureDriver, SimulatedLink

from backend.app.gestures import HOLD_TIME, NEUTRAL_TIME, Pose

STEP = 0.03


def pose(count, *, side="Right", fingers=None):
    return Pose("", count, side, (1 << count) - 1 if fingers is None else fingers, (320.0, 240.0), 120.0)


NO_HAND = Pose("No hand detected")
TWO_HANDS = Pose("Multiple hands detected")


class RecordingLink:
    def __init__(self):
        self.events: list[tuple] = []

    def pulse(self, generation, direction, deadline):
        self.events.append(("pulse", direction))
        return None

    def revoke(self, generation, cause):
        self.events.append(("revoke", cause))

    def probe(self):
        return True


class Harness:
    def __init__(self, allowed=True):
        self.allowed = allowed
        self.link = RecordingLink()
        self.driver = GestureDriver(self.link, lambda: self.allowed)
        self.now = 100.0

    def hold(self, p, seconds):
        steps = max(1, round(seconds / STEP))
        out = ("", "")
        for _ in range(steps):
            self.now += STEP
            out = self.driver.process_pose(p, self.now)
        return out

    def pulses(self):
        return [e[1] for e in self.link.events if e[0] == "pulse"]

    def revokes(self):
        return [e[1] for e in self.link.events if e[0] == "revoke"]


# --- DriveGate -------------------------------------------------------------------------------

def test_gate_requires_neutral_before_a_direction():
    g = DriveGate()
    assert g.step("forward", True) is None  # never saw neutral
    assert g.permission == "Disarmed"
    assert g.step("neutral", True) is None
    assert g.permission == "Arming"
    action = g.step("forward", True)
    assert action and action.kind == "pulse" and action.direction == "forward"
    assert g.step("forward", True).kind == "pulse"  # held: keeps pulsing


def test_gate_ignores_a_settling_hold_right_after_neutral():
    g = DriveGate()
    g.step("neutral", True)
    assert g.step("settling", True) is None


def test_gate_stops_on_release_invalid_and_change():
    g = DriveGate()
    g.step("neutral", True)
    g.step("left", True)
    assert g.step("neutral", True).cause == "InputReleased"
    g.step("right", True)  # neutral was seen again, so this arms
    assert g.step("invalid", True).cause == "InputInvalid"
    assert g.step("right", True) is None  # invalid wiped neutral: needs a fresh neutral
    g.step("neutral", True)
    g.step("forward", True)
    assert g.step("backward", True).cause == "InputChanged"
    assert g.step("backward", True) is None  # direction change needs neutral again


def test_gate_stops_when_driving_is_not_allowed_and_needs_fresh_neutral():
    g = DriveGate()
    g.step("neutral", True)
    g.step("forward", True)
    assert g.step("forward", False).cause == "DrivingNotAllowed"
    assert g.step("forward", True) is None
    assert g.permission == "Disarmed"


# --- GestureDriver with the real StableGesture ------------------------------------------------

def test_held_finger_counts_map_to_directions_after_neutral():
    for count, expected in ((1, "forward"), (2, "backward"), (3, "left"), (4, "right")):
        h = Harness()
        h.hold(pose(0), NEUTRAL_TIME + 0.2)
        assert h.pulses() == []
        h.hold(pose(count), HOLD_TIME + 0.3)
        assert h.pulses() and set(h.pulses()) == {expected}


def test_no_motion_without_a_neutral_first():
    h = Harness()
    h.hold(pose(1), 1.0)
    assert h.pulses() == []


def test_stop_cases_revoke_motion():
    for stop in (pose(0), pose(5), NO_HAND, TWO_HANDS):
        h = Harness()
        h.hold(pose(0), 0.3)
        h.hold(pose(1), 0.5)
        assert h.pulses()
        before = len(h.pulses())
        h.hold(stop, 0.3)
        assert len(h.pulses()) == before, stop
        assert h.revokes(), stop


def test_search_not_active_means_no_commands():
    h = Harness(allowed=False)
    h.hold(pose(0), 0.3)
    h.hold(pose(1), 0.5)
    assert h.pulses() == []


def test_fresh_neutral_is_required_after_pause_and_resume():
    h = Harness()
    h.hold(pose(0), 0.3)
    h.hold(pose(1), 0.5)
    assert h.pulses()
    h.allowed = False  # paused / candidate
    h.hold(pose(1), 0.2)
    assert h.revokes()
    n = len(h.pulses())
    h.allowed = True  # resumed while the operator still holds "forward"
    h.hold(pose(1), 0.6)
    assert len(h.pulses()) == n  # still held from before: must not move
    h.hold(pose(0), 0.3)
    h.hold(pose(1), 0.4)
    assert len(h.pulses()) > n


def test_halt_revokes_and_demands_a_fresh_neutral():
    h = Harness()
    h.hold(pose(0), 0.3)
    h.hold(pose(1), 0.5)
    h.driver.halt("EmergencyStop")
    assert h.revokes()[-1] == "EmergencyStop"
    n = len(h.pulses())
    h.hold(pose(1), 0.6)
    assert len(h.pulses()) == n
    h.hold(pose(0), 0.3)
    h.hold(pose(1), 0.4)
    assert len(h.pulses()) > n


def test_unavailable_input_stops_the_car_and_reports():
    h = Harness()
    h.hold(pose(0), 0.3)
    h.hold(pose(1), 0.5)
    h.driver.process_unavailable("camera unplugged")
    assert h.revokes()[-1] == "InputUnavailable"
    status = h.driver.status()
    assert status["error"] == "camera unplugged" and status["ready"] is False


def test_link_failure_halts_and_reports():
    class FailingLink(RecordingLink):
        def pulse(self, generation, direction, deadline):
            return "CommandUnavailable"

    link = FailingLink()
    driver = GestureDriver(link, lambda: True)
    now = 10.0
    for p, seconds in ((pose(0), 0.3), (pose(1), 0.5)):
        for _ in range(round(seconds / STEP)):
            now += STEP
            driver.process_pose(p, now)
    assert ("revoke", "CommandUnavailable") in link.events
    assert "CommandUnavailable" in driver.status()["error"]


# --- SimulatedLink ---------------------------------------------------------------------------

def test_simulated_link_logs_commands_and_expires_like_the_uno_deadman():
    t = [0.0]
    link = SimulatedLink(clock=lambda: t[0], deadman=0.6)
    link.pulse(1, "forward", 1.0)
    assert link.output == "forward"
    t[0] = 0.5
    assert link.output == "forward"
    t[0] = 0.7
    assert link.output is None  # no renewal inside 600 ms: stopped
    link.pulse(1, "left", 5.0)
    link.revoke(1, "InputReleased")
    assert [c for _, c in link.log][-3:] == ["F", "L", "S"]
    assert link.output is None


def test_simulated_link_ignores_an_expired_pulse():
    t = [10.0]
    link = SimulatedLink(clock=lambda: t[0])
    link.pulse(1, "forward", 9.0)
    assert link.output is None


# --- review fixes: atomic halt, stalled input, thread loop -----------------------------------

import threading  # noqa: E402
import time  # noqa: E402
from contextlib import contextmanager  # noqa: E402


class BlockingLink(RecordingLink):
    """A link whose pulse can be held open to interleave a halt from another thread."""

    def __init__(self):
        super().__init__()
        self.block = False
        self.entered = threading.Event()
        self.release = threading.Event()

    def pulse(self, generation, direction, deadline):
        if self.block:
            self.entered.set()
            self.release.wait(5)
        self.events.append(("pulse", direction))
        return None


def test_halt_cannot_slip_between_the_pulse_decision_and_the_link_call():
    link = BlockingLink()
    driver = GestureDriver(link, lambda: True)
    now = 100.0
    for p, seconds in ((pose(0), 0.3), (pose(1), 0.5)):
        for _ in range(round(seconds / STEP)):
            now += STEP
            driver.process_pose(p, now)
    assert ("pulse", "forward") in link.events
    link.block = True
    worker = threading.Thread(target=driver.process_pose, args=(pose(1), now + STEP))
    worker.start()
    assert link.entered.wait(2)  # the gesture thread decided to pulse and is inside the link call
    halter = threading.Thread(target=driver.halt, args=("Candidate",))
    halter.start()
    time.sleep(0.15)
    assert halter.is_alive()  # the halt waits instead of racing the in-flight pulse
    link.release.set()
    worker.join(2)
    halter.join(2)
    assert link.events[-1] == ("revoke", "Candidate")  # the stop always wins


def test_stale_input_revokes_a_held_move():
    h = Harness()
    h.hold(pose(0), 0.3)
    h.hold(pose(1), 0.5)
    assert h.driver.status()["permission"] == "Armed"
    assert not h.driver.check_stale(h.now + 0.1)  # fresh enough
    assert h.driver.check_stale(h.now + 0.5)  # no samples for 0.5 s
    assert h.revokes()[-1] == "InputUnavailable"
    assert h.driver.status()["label"] == "Gesture input stalled"
    assert not h.driver.check_stale(h.now + 1.0)  # nothing held any more


def test_stale_check_ignores_an_idle_driver():
    h = Harness()
    h.hold(pose(0), 0.3)
    assert not h.driver.check_stale(h.now + 5.0)


def test_status_reports_whether_driving_is_allowed_without_a_webcam():
    h = Harness(allowed=True)
    assert h.driver.status()["driving_allowed"] is True  # no frame processed yet
    h.allowed = False
    assert h.driver.status()["driving_allowed"] is False


def _wait_for(predicate, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def test_driver_thread_watchdog_revokes_when_the_camera_read_hangs():
    t0 = time.monotonic()
    release = threading.Event()

    @contextmanager
    def camera():
        def read():
            if time.monotonic() - t0 > 0.7:
                release.wait(10)  # a frozen USB camera: no frame and no exception
                raise OSError("camera gone")
            time.sleep(0.02)
            return object()

        yield read

    @contextmanager
    def recognizer():
        yield lambda frame: pose(0) if time.monotonic() - t0 < 0.3 else pose(1)

    link = RecordingLink()
    driver = GestureDriver(link, lambda: True, open_camera=camera, open_recognizer=recognizer)
    driver.start()
    try:
        assert _wait_for(lambda: ("pulse", "forward") in link.events, 3)
        # the read is now frozen; the watchdog (not an exception) must stop the car
        assert _wait_for(lambda: ("revoke", "InputUnavailable") in link.events, 3)
        assert not release.is_set()
        assert "stalled" in driver.status()["label"]
    finally:
        release.set()
        driver.close()


def test_driver_thread_stops_and_retries_when_the_recognizer_raises():
    calls = {"n": 0, "opens": 0}

    @contextmanager
    def camera():
        calls["opens"] += 1
        yield lambda: (time.sleep(0.02), object())[1]

    @contextmanager
    def recognizer():
        def recognize(frame):
            calls["n"] += 1
            if calls["n"] == 15:
                raise RuntimeError("model failed")
            return pose(0) if calls["n"] < 8 else pose(1)

        yield recognize

    link = RecordingLink()
    driver = GestureDriver(link, lambda: True, open_camera=camera, open_recognizer=recognizer)
    driver.start()
    try:
        assert _wait_for(lambda: ("revoke", "InputUnavailable") in link.events, 5)
        assert _wait_for(lambda: calls["opens"] >= 2, 5)  # it reopens the devices
        assert driver.status()["error"] is not None or driver.status()["ready"]
    finally:
        driver.close()
    assert link.events[-1][0] == "revoke"  # shutdown always ends on a stop
