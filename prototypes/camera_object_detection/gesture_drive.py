"""PROTOTYPE (unqualified Fixture): laptop-webcam finger gestures -> ASCII F/B/L/R/S car commands.

Reuses the production gesture classifier (``backend.app.gestures``) and the production BLE
terminal link (``backend.app.ble_terminal_link``). The gate below mirrors the production
``Motion`` rule: movement needs a validated neutral first, then a held direction, and anything
else stops. This prototype does not claim qualification.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from collections import deque
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.app.gestures import Pose, StableGesture  # noqa: E402
from backend.app.motion import DIRECTIONS, Direction  # noqa: E402

LOGGER = logging.getLogger(__name__)

PULSE_WINDOW = 0.3  # seconds a pulse stays valid; the Uno deadman is 600 ms
STALE_AFTER = 0.3  # seconds without a processed webcam sample before a held move is revoked
WATCHDOG_INTERVAL = 0.05
RETRY_SECONDS = 0.5
COMMAND_LOG = 40
PREVIEW_BYTES = 200_000


class CarLink(Protocol):
    """The subset of ``BleTerminalCommandLink`` the driver uses."""

    def pulse(self, generation: int, direction: Direction, deadline: float) -> str | None: ...
    def revoke(self, generation: int, cause: str) -> None: ...
    def probe(self) -> bool: ...


class SimulatedLink:
    """Stand-in for the HC-05 link with the same surface; records what would be sent."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, deadman: float = 0.6) -> None:
        self._clock = clock
        self._deadman = deadman
        self._lock = threading.Lock()
        self._direction: Direction | None = None
        self._last_pulse = 0.0
        self.log: deque[tuple[float, str]] = deque(maxlen=COMMAND_LOG)

    def start(self) -> None:
        self.log.append((self._clock(), "S"))

    def close(self) -> None:
        self.revoke(0, "Shutdown")

    def probe(self) -> bool:
        return True

    @property
    def cause(self) -> str | None:
        return None

    @property
    def failure(self) -> str:
        return "CommandUnavailable"

    @property
    def output(self) -> Direction | None:
        with self._lock:
            if self._direction and self._clock() - self._last_pulse < self._deadman:
                return self._direction
            return None

    def pulse(self, generation: int, direction: Direction, deadline: float) -> str | None:
        del generation
        now = self._clock()
        if now >= deadline:
            return None
        with self._lock:
            changed = direction != self._direction
            self._direction, self._last_pulse = direction, now
        if changed:
            self.log.append((now, direction[0].upper()))
        return None

    def revoke(self, generation: int, cause: str) -> None:
        del generation, cause
        with self._lock:
            was = self._direction
            self._direction = None
        if was is not None:
            self.log.append((self._clock(), "S"))

    def take_proximity(self) -> tuple[Any, ...]:
        return ()


@dataclass(frozen=True)
class Action:
    kind: str  # "pulse" | "revoke"
    direction: Direction | None = None
    cause: str = ""


class DriveGate:
    """Neutral-first, hold-to-move gate (pure logic, no I/O)."""

    def __init__(self) -> None:
        self.generation = 0
        self.direction: Direction | None = None
        self.neutral = False

    @property
    def permission(self) -> str:
        if self.direction is not None:
            return "Armed"
        return "Arming" if self.neutral else "Disarmed"

    def reset(self) -> None:
        self.direction = None
        self.neutral = False

    def step(self, intent: str, allowed: bool) -> Action | None:
        held = self.direction is not None
        if not allowed:
            self.reset()
            return Action("revoke", cause="DrivingNotAllowed") if held else None
        if intent == "settling" and not held:
            return None  # a hold forming right after neutral is not yet permission to move
        if intent not in DIRECTIONS:
            self.direction = None
            self.neutral = intent == "neutral"
            if held:
                return Action("revoke", cause="InputReleased" if intent == "neutral" else "InputInvalid")
            return None
        if held and self.direction != intent:
            self.direction = None
            self.neutral = False
            return Action("revoke", cause="InputChanged")
        if not held and self.neutral:
            self.generation += 1
            self.direction = intent  # type: ignore[assignment]
        if self.direction is not None:
            return Action("pulse", direction=self.direction)
        return None


class GestureDriver:
    """Reads webcam frames, classifies finger gestures and drives the car link."""

    def __init__(
        self,
        link: CarLink,
        drive_allowed: Callable[[], bool],
        *,
        open_camera: Callable[[], AbstractContextManager[Callable[[], Any]]] | None = None,
        open_recognizer: Callable[[], AbstractContextManager[Callable[[Any], Pose]]] | None = None,
        encode: Callable[[Any, str, int], bytes] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._link = link
        self._allowed = drive_allowed
        self._open_camera, self._open_recognizer, self._encode = open_camera, open_recognizer, encode
        self._clock = clock
        # Re-entrant: halt() and process_pose() run link calls under the lock so a halt from another
        # thread can never be followed by a pulse decided before it.
        self._lock = threading.RLock()
        self._gate = DriveGate()
        self._stable = StableGesture()
        self._sequence = 0
        self._was_allowed = False
        self._intent = "invalid"
        self._label = "Waiting for webcam"
        self._error: str | None = None
        self._link_error: str | None = None
        self._ready = False
        self._preview: tuple[int, bytes] | None = None
        self._preview_seq = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._watchdog: threading.Thread | None = None
        self._last_input_at = clock()

    # --- control ---------------------------------------------------------------------------

    def halt(self, cause: str) -> None:
        """Revoke motion now and require a fresh neutral + hold (stop, pause, estop, match)."""
        with self._lock:
            self._gate.reset()
            self._stable = StableGesture()
            try:
                self._link.revoke(self._gate.generation, cause)
            except OSError as exc:
                LOGGER.warning("Revoke failed (%s); the Uno deadman still stops the car.", exc)

    def process_pose(self, pose: Pose, now: float | None = None) -> tuple[str, str]:
        """Run one recognized pose through stability, the gate and the link (atomically)."""
        at = self._clock() if now is None else now
        with self._lock:
            allowed = self._allowed()
            if allowed and not self._was_allowed:
                self._stable = StableGesture()  # a fresh neutral + hold after every (re)start
            self._was_allowed = allowed
            self._sequence += 1
            self._last_input_at = at
            intent, label = self._stable.accept(pose, at, self._sequence)
            action = self._gate.step(intent, allowed)
            generation = self._gate.generation
            self._intent, self._label = intent, label
            self._error = None
            if action is None:
                return intent, label
            if action.kind == "pulse" and action.direction is not None:
                failure = self._link.pulse(generation, action.direction, at + PULSE_WINDOW)
                if failure:
                    self.halt(failure)
                self._link_error = f"Car link: {failure}" if failure else None
            else:
                try:
                    self._link.revoke(generation, action.cause)
                except OSError as exc:
                    LOGGER.warning("Revoke failed (%s)", exc)
            return intent, label

    def check_stale(self, now: float | None = None) -> bool:
        """Revoke a held move when webcam input stalls (a hung read or recognizer raises nothing)."""
        at = self._clock() if now is None else now
        with self._lock:
            if self._gate.direction is None or at - self._last_input_at <= STALE_AFTER:
                return False
            self.halt("InputUnavailable")
            self._intent, self._label = "invalid", "Gesture input stalled"
            self._error = "Webcam or recognizer stopped producing samples"
            return True

    def process_unavailable(self, reason: str) -> None:
        """Webcam or recognizer failure: stop the car and report."""
        self.halt("InputUnavailable")
        with self._lock:
            self._intent, self._label, self._error, self._ready = "invalid", reason, reason, False

    # --- thread ----------------------------------------------------------------------------

    def start(self) -> None:
        if self._open_camera is None or self._open_recognizer is None:
            return
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="gesture-driver", daemon=True)
            self._thread.start()
            self._watchdog = threading.Thread(target=self._watch, name="gesture-watchdog", daemon=True)
            self._watchdog.start()

    def _watch(self) -> None:
        while not self._stop.wait(WATCHDOG_INTERVAL):
            self.check_stale()

    def close(self) -> None:
        self._stop.set()
        self.halt("Shutdown")
        for thread in (self._thread, self._watchdog):
            if thread is not None:
                thread.join(timeout=3.0)
        self.halt("Shutdown")

    def _run(self) -> None:
        assert self._open_camera is not None and self._open_recognizer is not None
        while not self._stop.is_set():
            try:
                with self._open_camera() as read, self._open_recognizer() as recognize:
                    with self._lock:
                        self._ready = True
                    while not self._stop.is_set():
                        bgr = read()
                        pose = recognize(bgr)
                        intent, label = self.process_pose(pose)
                        self._render(bgr, intent, label)
            except Exception as exc:  # noqa: BLE001 - any capture/model fault must stop the car
                if self._stop.is_set():
                    break
                LOGGER.warning("Gesture input unavailable (%s); retrying in %.1fs", exc, RETRY_SECONDS)
                self.process_unavailable(str(exc) or type(exc).__name__)
                self._stop.wait(RETRY_SECONDS)

    def _render(self, bgr: Any, intent: str, label: str) -> None:
        if self._encode is None:
            return
        try:
            jpeg = self._encode(bgr, label, PREVIEW_BYTES)
        except Exception as exc:  # noqa: BLE001 - preview only
            LOGGER.debug("Preview encode failed: %s", exc)
            return
        with self._lock:
            self._preview_seq += 1
            self._preview = (self._preview_seq, jpeg)

    # --- read side -------------------------------------------------------------------------

    def preview(self) -> tuple[int, bytes] | None:
        with self._lock:
            return self._preview

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ready": self._ready,
                "intent": self._intent,
                "label": self._label,
                "permission": self._gate.permission,
                "driving_allowed": bool(self._allowed()),
                "error": self._link_error or self._error,
            }
