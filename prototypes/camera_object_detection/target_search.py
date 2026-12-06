"""PROTOTYPE (unqualified Fixture): search state machine and continuous detection loop.

The AI only suggests. A match stops the car and waits for a human Confirm or Reject; visual
similarity alone never sets Found.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from io import BytesIO
from typing import Any, Callable, Protocol

from PIL import Image, ImageDraw

LOGGER = logging.getLogger(__name__)

IDLE, SEARCHING, PAUSED, CANDIDATE, FOUND = "idle", "searching", "paused", "candidate", "found"
Box = tuple[float, float, float, float]


def iou(a: Box, b: Box) -> float:
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def _box(det: dict[str, Any]) -> Box:
    return (float(det["x1"]), float(det["y1"]), float(det["x2"]), float(det["y2"]))


@dataclass(frozen=True)
class Candidate:
    box: Box
    score: float
    width: int
    height: int
    at: float
    evidence_jpeg: bytes


def draw_evidence(jpeg: bytes, box: Box, label: str, score: float) -> bytes:
    """Return the frame with the candidate box drawn on it (kept in memory only)."""
    with Image.open(BytesIO(jpeg)) as img:
        canvas = img.convert("RGB")
    draw = ImageDraw.Draw(canvas)
    draw.rectangle(box, outline=(245, 158, 11), width=3)
    draw.text((box[0] + 4, max(0.0, box[1] - 14)), f"{label} {score:.2f}", fill=(245, 158, 11))
    out = BytesIO()
    canvas.save(out, format="JPEG", quality=88)
    return out.getvalue()


class SearchController:
    """Thread-safe state machine: idle, searching, paused, candidate, found."""

    def __init__(
        self,
        *,
        match_conf: float = 0.45,
        consecutive: int = 3,
        same_iou: float = 0.3,
        suppress_clear_frames: int = 5,
        label: str = "target",
        clock: Callable[[], float] = time.monotonic,
        on_halt: Callable[[str], None] | None = None,
    ) -> None:
        self.match_conf = match_conf
        self.consecutive = max(1, consecutive)
        self.same_iou = same_iou
        self.suppress_clear_frames = max(1, suppress_clear_frames)
        self.label = label
        self._clock = clock
        self._on_halt = on_halt
        self._lock = threading.Lock()
        self._state = IDLE
        self._streak: tuple[Box, int] | None = None
        self._suppressed: list[list[Any]] = []  # [box, frames_missing]
        self._candidate: Candidate | None = None
        self._found: Candidate | None = None
        self._rejected = 0

    # --- read side -------------------------------------------------------------------------

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    def driving_allowed(self) -> bool:
        with self._lock:
            return self._state == SEARCHING

    def candidate(self) -> Candidate | None:
        with self._lock:
            return self._candidate

    def evidence(self) -> bytes | None:
        with self._lock:
            shown = self._found or self._candidate
            return shown.evidence_jpeg if shown else None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            shown = self._candidate or self._found
            return {
                "state": self._state,
                "match_conf": self.match_conf,
                "consecutive_required": self.consecutive,
                "streak": self._streak[1] if self._streak else 0,
                "suppressed": len(self._suppressed),
                "rejected": self._rejected,
                "candidate": None if shown is None else {
                    "box": list(shown.box), "score": round(shown.score, 3),
                    "width": shown.width, "height": shown.height,
                },
            }

    # --- commands --------------------------------------------------------------------------

    def _halt(self, cause: str) -> None:
        if self._on_halt is not None:
            self._on_halt(cause)

    def start(self) -> bool:
        with self._lock:
            if self._state in (SEARCHING, CANDIDATE):
                return False  # already running (a restart would wipe reject suppression) or awaiting review
            self._state = SEARCHING
            self._streak = None
            self._suppressed.clear()
            self._candidate = self._found = None
            self._rejected = 0
        return True

    def pause(self) -> bool:
        with self._lock:
            if self._state != SEARCHING:
                return False
            self._state = PAUSED
            self._streak = None
        self._halt("Paused")
        return True

    def resume(self) -> bool:
        with self._lock:
            if self._state != PAUSED:
                return False
            self._state = SEARCHING
            self._streak = None
        return True

    def stop(self) -> None:
        with self._lock:
            self._state = IDLE
            self._streak = None
            self._candidate = None
        self._halt("SearchStopped")

    def emergency_stop(self) -> None:
        """Pause the search (or keep a pending candidate) and always revoke motion."""
        with self._lock:
            if self._state == SEARCHING:
                self._state = PAUSED
            self._streak = None
        self._halt("EmergencyStop")

    def confirm(self) -> bool:
        with self._lock:
            if self._state != CANDIDATE or self._candidate is None:
                return False
            self._state = FOUND
            self._found, self._candidate = self._candidate, None
        self._halt("Found")
        return True

    def reject(self) -> bool:
        with self._lock:
            if self._state != CANDIDATE or self._candidate is None:
                return False
            self._suppressed.append([self._candidate.box, 0])
            self._rejected += 1
            self._candidate = None
            self._streak = None
            self._state = SEARCHING
        self._halt("CandidateRejected")
        return True

    # --- detection input -------------------------------------------------------------------

    def observe(self, detections: list[dict[str, Any]], jpeg: bytes, width: int, height: int) -> Candidate | None:
        """Feed one frame's detections. Returns a Candidate when one is raised."""
        raised: Candidate | None = None
        with self._lock:
            if self._state != SEARCHING:
                return None
            boxes = [(_box(d), float(d["score"])) for d in detections]
            self._update_suppression([b for b, _ in boxes])
            eligible = [
                (b, s) for b, s in boxes
                if s >= self.match_conf and not any(iou(b, sup[0]) >= self.same_iou for sup in self._suppressed)
            ]
            if not eligible:
                self._streak = None
                return None
            best_box, best_score = max(eligible, key=lambda item: item[1])
            if self._streak and iou(best_box, self._streak[0]) >= self.same_iou:
                self._streak = (best_box, self._streak[1] + 1)
            else:
                self._streak = (best_box, 1)
            if self._streak[1] < self.consecutive:
                return None
            evidence = draw_evidence(jpeg, best_box, self.label, best_score)
            raised = Candidate(best_box, best_score, width, height, self._clock(), evidence)
            self._candidate = raised
            self._state = CANDIDATE
            self._streak = None
        self._halt("Candidate")
        return raised

    def _update_suppression(self, seen: list[Box]) -> None:
        kept: list[list[Any]] = []
        for entry in self._suppressed:
            if any(iou(entry[0], box) >= self.same_iou for box in seen):
                entry[1] = 0
                entry[0] = next(b for b in seen if iou(entry[0], b) >= self.same_iou)
                kept.append(entry)
            else:
                entry[1] += 1
                if entry[1] < self.suppress_clear_frames:
                    kept.append(entry)
        self._suppressed = kept


class _Engine(Protocol):
    prompt_set: bool

    def detect(self, *, frame_bgr: Any, width: int, height: int, conf: float) -> dict[str, Any]: ...


class _Camera(Protocol):
    def latest(self) -> Any: ...


class DetectionRunner:
    """Runs the detector on the newest camera frame while the search is active."""

    def __init__(
        self,
        engine: _Engine,
        camera: _Camera,
        controller: SearchController,
        decode: Callable[[bytes], tuple[Any, int, int]],
        *,
        detect_conf: float = 0.15,
        idle_sleep: float = 0.02,
    ) -> None:
        self._engine, self._camera, self._controller, self._decode = engine, camera, controller, decode
        self._detect_conf = detect_conf
        self._idle_sleep = idle_sleep
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._last_seq = 0
        self._last: dict[str, Any] | None = None
        self._error: str | None = None
        self._frames = 0

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="detection", daemon=True)
            self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"last": self._last, "error": self._error, "frames_scanned": self._frames}

    def step(self) -> bool:
        """Process at most one new frame. Returns True if a frame was scanned."""
        if self._controller.state != SEARCHING or not self._engine.prompt_set:
            return False
        frame = self._camera.latest()
        if frame is None or frame.seq == self._last_seq:
            return False
        self._last_seq = frame.seq
        try:
            bgr, width, height = self._decode(frame.jpeg)
            result = self._engine.detect(frame_bgr=bgr, width=width, height=height, conf=self._detect_conf)
        except Exception as exc:  # noqa: BLE001 - keep scanning; surface the error in state
            with self._lock:
                self._error = f"{type(exc).__name__}: {exc}"
            return False
        with self._lock:
            self._error = None
            self._frames += 1
            self._last = {
                "seq": frame.seq, "width": width, "height": height,
                "latency_ms": result.get("latency_ms"), "detections": result["detections"],
            }
        self._controller.observe(result["detections"], frame.jpeg, width, height)
        return True

    def _run(self) -> None:
        while not self._stop.is_set():
            if not self.step():
                self._stop.wait(self._idle_sleep)
