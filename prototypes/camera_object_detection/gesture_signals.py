"""PROTOTYPE (unqualified Fixture): laptop-webcam hand gestures -> direct signals 1/2/3/4 and 0/STOP.

Reuses the repository's computer-vision code without duplicating it:

* ``backend.app.webcam`` opens the real Windows DirectShow camera, the pinned local
  ``hand_landmarker.task`` (size + SHA-256 checked) and renders the mirrored preview;
* ``backend.app.gestures`` (``classify`` via the landmarker, ``StableGesture``) decides when a
  finger count has been held long enough.

Signals are emitted straight from the stabilized finger count: 1 finger -> ``1`` (forward),
2 -> ``2`` (backward), 3 -> ``3`` (left), 4 -> ``4`` (right). A fist, 5 fingers, no hand, two
hands, an unclear/border pose or a pose still stabilizing is ``0`` / STOP. There is no
neutral-first gate and nothing is sent over BLE or Serial: signals only go to this server's UI.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from local_assets import GUARD

from backend.app.gestures import Pose, StableGesture

LOGGER = logging.getLogger(__name__)

# backend/GESTURES.md: joining the capture thread before an in-flight DirectShow read and
# release() finish makes the next open stall for >10 s; never wait less than 1.5 s.
JOIN_TIMEOUT_SECONDS = 2.0
RETRY_SECONDS = 0.5
STALE_SECONDS = 0.5
PREVIEW_BYTES = 200_000
EVENT_LOG = 200
FPS_WINDOW = 20

SIGNALS = {"forward": 1, "backward": 2, "left": 3, "right": 4}
SIGNAL_NAMES = {0: "STOP", 1: "forward", 2: "backward", 3: "left", 4: "right"}

OpenCamera = Callable[[], AbstractContextManager[Callable[[], Any]]]
OpenRecognizer = Callable[[], AbstractContextManager[Callable[[Any], Pose]]]
Encode = Callable[[Any, str, int], bytes]


def signal_for(intent: str) -> int:
    """Map a ``StableGesture`` intent to the direct signal (anything not a held direction is 0)."""
    return SIGNALS.get(intent, 0)


@dataclass(frozen=True)
class SignalEvent:
    id: int
    signal: int
    name: str
    label: str
    at: float
    time: str

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "signal": self.signal, "name": self.name, "label": self.label, "time": self.time}


@dataclass(frozen=True)
class _Frame:
    epoch: int
    seq: int
    at: float
    bgr: Any


def _fps(times: deque[float], now: float) -> float:
    if len(times) >= 2 and times[-1] > times[0] and now - times[-1] < 2.0:
        return round((len(times) - 1) / (times[-1] - times[0]), 1)
    return 0.0


class GestureSignalWorker:
    """Capture + recognition threads for Tab 2; restartable, exclusive with Tab 1."""

    def __init__(
        self,
        open_camera: OpenCamera,
        open_recognizer: OpenRecognizer,
        encode: Encode | None,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], datetime] = datetime.now,
        join_timeout: float = JOIN_TIMEOUT_SECONDS,
    ) -> None:
        if join_timeout < 1.5:
            raise ValueError("DirectShow needs a join timeout of at least 1.5 s.")
        self._open_camera, self._open_recognizer, self._encode = open_camera, open_recognizer, encode
        self._clock, self._wall = clock, wall
        self.join_timeout = join_timeout
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._stop.set()
        self._threads: list[threading.Thread] = []
        self._frame: _Frame | None = None
        self._epoch = 0
        self._signal = 0
        self._label = "Idle"
        self._intent = "invalid"
        self._fingers: int | None = None
        self._camera_open = False
        self._recognizer_ready = False
        self._camera_error: str | None = None
        self._recognizer_error: str | None = None
        self._captured: deque[float] = deque(maxlen=FPS_WINDOW)
        self._recognized: deque[float] = deque(maxlen=FPS_WINDOW)
        self._preview: tuple[int, bytes] | None = None
        self._preview_seq = 0
        self._events: deque[SignalEvent] = deque(maxlen=EVENT_LOG)
        self._event_id = 0
        self._event_cond = threading.Condition()

    # --- lifecycle -------------------------------------------------------------------------

    @property
    def running(self) -> bool:
        return not self._stop.is_set()

    def start(self) -> None:
        with self._cond:
            if self._stop.is_set() is False:
                return
            lingering = [t for t in self._threads if t.is_alive()]
        for thread in lingering:  # a slow DirectShow release from the previous run
            thread.join(timeout=self.join_timeout)
        stop = threading.Event()
        with self._cond:
            self._stop = stop
            self._frame = None
            self._threads = [
                threading.Thread(target=self._capture, args=(stop,), name="gesture-capture", daemon=True),
                threading.Thread(target=self._recognize, args=(stop,), name="gesture-recognize", daemon=True),
            ]
            threads = list(self._threads)
        for thread in threads:
            thread.start()

    def stop(self) -> None:
        """Stop both threads, wait >= 1.5 s for DirectShow to release, then emit a final STOP."""
        with self._cond:
            self._stop.set()
            self._cond.notify_all()
            threads = list(self._threads)
        for thread in threads:
            thread.join(timeout=self.join_timeout)
        for thread in threads:
            if thread.is_alive():
                LOGGER.warning("%s did not finish within %.1fs", thread.name, self.join_timeout)
        with self._cond:
            self._frame = None
            self._preview = None
            self._camera_open = self._recognizer_ready = False
            self._captured.clear()
            self._recognized.clear()
        self._set_signal(0, "Stopped (Tab 2 inactive)", "invalid", None)

    close = stop

    # --- read side -------------------------------------------------------------------------

    def preview(self) -> tuple[int, bytes] | None:
        with self._cond:
            return self._preview

    def status(self) -> dict[str, Any]:
        now = self._clock()
        with self._cond:
            return {
                "running": not self._stop.is_set(),
                "signal": self._signal,
                "name": SIGNAL_NAMES[self._signal],
                "label": self._label,
                "intent": self._intent,
                "fingers": self._fingers,
                "camera_open": self._camera_open,
                "recognizer_ready": self._recognizer_ready,
                "capture_fps": _fps(self._captured, now),
                "recognition_fps": _fps(self._recognized, now),
                "error": self._camera_error or self._recognizer_error,
                "last_event_id": self._event_id,
            }

    def events_after(self, after: int) -> list[SignalEvent]:
        with self._event_cond:
            return [event for event in self._events if event.id > after]

    def wait_events(self, after: int, timeout: float) -> list[SignalEvent]:
        with self._event_cond:
            self._event_cond.wait_for(lambda: self._event_id > after, timeout=timeout)
            return [event for event in self._events if event.id > after]

    def clear_events(self) -> int:
        with self._event_cond:
            self._events.clear()
            return self._event_id

    # --- signal state ----------------------------------------------------------------------

    def _set_signal(self, signal: int, label: str, intent: str, fingers: int | None) -> SignalEvent | None:
        with self._cond:
            changed = signal != self._signal
            self._signal, self._label, self._intent, self._fingers = signal, label, intent, fingers
        if not changed:
            return None
        with self._event_cond:
            self._event_id += 1
            event = SignalEvent(self._event_id, signal, SIGNAL_NAMES[signal], label, self._clock(),
                                self._wall().isoformat(timespec="milliseconds"))
            self._events.append(event)
            self._event_cond.notify_all()
        LOGGER.info("Gesture signal %s (%s)", signal if signal else "0/STOP", label)
        return event

    def process(self, stable: StableGesture, pose: Pose, at: float, sequence: int) -> SignalEvent | None:
        """Run one recognized pose through ``StableGesture`` and update the direct signal."""
        intent, label = stable.accept(pose, at, sequence)
        signal = signal_for(intent)
        if signal == 0 and intent == "neutral":
            label = "0 fingers - STOP"
        return self._set_signal(signal, label, intent, pose.count)

    # --- threads ---------------------------------------------------------------------------

    def _capture(self, stop: threading.Event) -> None:
        last_error: str | None = None
        while not stop.is_set():
            try:
                with self._open_camera() as read:
                    with self._cond:
                        self._epoch += 1
                        epoch, seq = self._epoch, 0
                        self._camera_open, self._camera_error = True, None
                    last_error = None
                    while not stop.is_set():
                        bgr = read()
                        at = self._clock()
                        seq += 1
                        with self._cond:
                            if stop.is_set():
                                break
                            self._frame = _Frame(epoch, seq, at, bgr)
                            self._captured.append(at)
                            label = self._label if self._recognizer_ready else "Starting hand recognizer..."
                            self._cond.notify_all()
                        self._render(bgr, label)
            except Exception as exc:  # noqa: BLE001 - camera faults are reported and retried
                detail = str(exc) or type(exc).__name__
                if detail != last_error:
                    LOGGER.warning("Webcam unavailable (%s); retrying in %.1fs", detail, RETRY_SECONDS)
                last_error = detail
                with self._cond:
                    self._camera_open, self._camera_error, self._frame = False, detail, None
                    self._cond.notify_all()
            finally:
                with self._cond:
                    self._camera_open = False
            if not stop.is_set():
                stop.wait(RETRY_SECONDS)

    def _render(self, bgr: Any, label: str) -> None:
        if self._encode is None:
            return
        try:
            jpeg = self._encode(bgr, label, PREVIEW_BYTES)
        except Exception as exc:  # noqa: BLE001 - preview only
            LOGGER.debug("Preview encode failed: %s", exc)
            return
        with self._cond:
            self._preview_seq += 1
            self._preview = (self._preview_seq, jpeg)

    def _recognize(self, stop: threading.Event) -> None:
        last_error: str | None = None
        with GUARD.deny():  # the local hand landmarker never needs the network
            while not stop.is_set():
                try:
                    with self._open_recognizer() as recognize:
                        with self._cond:
                            self._recognizer_ready, self._recognizer_error = True, None
                        last_error = None
                        self._recognize_loop(stop, recognize)
                except Exception as exc:  # noqa: BLE001 - recognizer faults are reported and retried
                    detail = str(exc) or type(exc).__name__
                    if detail != last_error:
                        LOGGER.warning("Hand recognizer unavailable (%s); retrying in %.1fs", detail, RETRY_SECONDS)
                    last_error = detail
                    with self._cond:
                        self._recognizer_ready, self._recognizer_error = False, detail
                    self._set_signal(0, "Hand recognizer unavailable", "invalid", None)
                    stop.wait(RETRY_SECONDS)
                finally:
                    with self._cond:
                        self._recognizer_ready = False

    def _recognize_loop(self, stop: threading.Event, recognize: Callable[[Any], Pose]) -> None:
        previous: _Frame | None = None
        stable = StableGesture()
        recognized = 0
        while not stop.is_set():
            with self._cond:
                self._cond.wait_for(
                    lambda prev=previous: stop.is_set() or (self._frame is not None and self._frame is not prev),
                    timeout=0.1,
                )
                frame = self._frame
            if stop.is_set():
                return
            if frame is None or frame is previous:
                if self._signal and (frame is None or self._clock() - frame.at > STALE_SECONDS):
                    self._set_signal(0, "Webcam stalled - STOP", "invalid", None)
                continue
            if previous is None or frame.epoch != previous.epoch:
                stable, recognized = StableGesture(), 0  # new camera session: re-stabilize
            previous = frame
            pose = recognize(frame.bgr)
            recognized += 1
            with self._cond:
                self._recognized.append(self._clock())
            if stop.is_set():
                return
            self.process(stable, pose, frame.at, recognized)
