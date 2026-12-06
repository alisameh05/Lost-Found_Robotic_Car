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
