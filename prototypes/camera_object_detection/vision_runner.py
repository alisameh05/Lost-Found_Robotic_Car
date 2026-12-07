"""PROTOTYPE (unqualified Fixture): local YOLOE detection of named classes on the ESP32-CAM stream.

* Only the pinned local checkpoints ``yoloe-26s-seg.pt`` (default) and ``yoloe-26n-seg.pt`` are
  loaded, after an exact size + SHA-256 check, with ``YOLO_OFFLINE=true`` /
  ``YOLO_AUTOINSTALL=false`` and the per-thread network-denial guard active.
* The checkpoints have no built-in vocabulary, so classes are always set by a prompt:
  - **Text** (default): class names are tokenized locally (``clip_tokenizer``) and encoded by the
    pinned local MobileCLIP2 text encoder (``mobileclip2_b.ts``, the encoder YOLOE-26 was trained
    with), then passed through the model's own text head (``get_tpe``) and ``set_classes``. The
    embeddings are cached per model + class list, and the encoder is freed right after use.
    ``DEFAULT_CLASSES`` (the 80 COCO classes plus common lost items) is detected out of the box.
  - **Visual** (teach by example): a reference image with one or more named boxes; each distinct
    class name becomes one class id (case-insensitive, first appearance first), encoded once by
    ``YOLOEVPSegPredictor``.
* Inference runs at the ``MIN_CONF`` floor so the best score per class is reported even when it
  falls below the user threshold; only detections at or above the threshold are drawn.
* ``VisionRunner`` runs inference on the newest ESP32-CAM frame only while Tab 1 is active.
  Stopping it releases the model (GPU memory) but keeps the prompt so it is re-encoded when
  Tab 1 becomes active again.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any, Protocol

import numpy as np
from clip_tokenizer import ALLOWED_NAME
from local_assets import (
    CLIP_VOCAB,
    GUARD,
    REPO_ROOT,
    TEXT_ENCODER,
    YOLOE_MODELS,
    enforce_offline_env,
    verify_asset,
)
from PIL import Image

LOGGER = logging.getLogger(__name__)

IMAGE_SIZE = 640
DEFAULT_CONF = 0.25
MIN_CONF, MAX_CONF = 0.05, 0.95
MAX_LABEL = 40
MAX_BOXES = 20
MAX_CLASSES = 10
MAX_TEXT_CLASSES = 150
HINT_CLASSES = 10
MAX_DETECTIONS = 100
COCO_CLASSES = (
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat", "traffic light",
    "fire hydrant", "stop sign", "parking meter", "bench", "bird", "cat", "dog", "horse", "sheep", "cow",
    "elephant", "bear", "zebra", "giraffe", "backpack", "umbrella", "handbag", "tie", "suitcase", "frisbee",
    "skis", "snowboard", "sports ball", "kite", "baseball bat", "baseball glove", "skateboard", "surfboard",
    "tennis racket", "bottle", "wine glass", "cup", "fork", "knife", "spoon", "bowl", "banana", "apple",
    "sandwich", "orange", "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair", "couch",
    "potted plant", "bed", "dining table", "toilet", "tv", "laptop", "mouse", "remote", "keyboard",
    "cell phone", "microwave", "oven", "toaster", "sink", "refrigerator", "book", "clock", "vase",
    "scissors", "teddy bear", "hair drier", "toothbrush",
)
LOST_ITEM_CLASSES = (
    "keys", "wallet", "glasses", "sunglasses", "earbuds", "headphones", "wristwatch", "charger",
    "id card", "notebook", "pen", "hat", "jacket", "shoe", "ring",
)
DEFAULT_CLASSES = COCO_CLASSES + LOST_ITEM_CLASSES
FPS_WINDOW = 20
JOIN_TIMEOUT = 5.0
ULTRALYTICS_CONFIG_DIR = REPO_ROOT / ".local-runtime" / "prototype-ultralytics-config"

Box = tuple[float, float, float, float]


def clamp_conf(value: object) -> float:
    try:
        conf = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError("Confidence must be a number.") from exc
    if not math.isfinite(conf):
        raise ValueError("Confidence must be finite.")
    return max(MIN_CONF, min(MAX_CONF, conf))


def decode_image(raw: bytes) -> tuple[np.ndarray, int, int]:
    """Decode JPEG/PNG bytes into a BGR array and (width, height)."""
    with Image.open(BytesIO(raw)) as img:
        if img.format not in ("JPEG", "PNG"):
            raise ValueError("Only JPEG or PNG images are supported.")
        rgb = img.convert("RGB")
        width, height = rgb.size
        bgr = np.array(rgb)[:, :, ::-1].copy()
    return bgr, width, height


def roi_to_xyxy(roi_xywh: list[float], width: int, height: int) -> Box:
    if len(roi_xywh) != 4:
        raise ValueError("ROI must be [x, y, w, h].")
    x, y, w, h = (float(v) for v in roi_xywh)
    if not all(math.isfinite(v) for v in (x, y, w, h)) or w <= 2 or h <= 2:
        raise ValueError("Draw a box larger than 2 px on the reference image.")
    x1 = max(0.0, min(float(width - 1), x))
    y1 = max(0.0, min(float(height - 1), y))
    x2 = max(x1 + 2.0, min(float(width), x + w))
    y2 = max(y1 + 2.0, min(float(height), y + h))
    return x1, y1, x2, y2


def normalize_class_name(raw: object) -> str:
    name = " ".join(str(raw or "").split())[:MAX_LABEL]
    if not name:
        raise ValueError("Every box needs a class name (e.g. bottle, phone, keys).")
    return name


def filter_rows(
    rows: list[list[float]], width: int, height: int, conf: float, names: tuple[str, ...],
) -> tuple[list[dict[str, Any]], dict[str, float]]:
    """Detections at or above ``conf`` with their class name, plus the best score per class.

    The best score is reported even below the threshold so the UI can say "keys 0.18, below 0.25"
    instead of silently showing nothing.
    """
    detections: list[dict[str, Any]] = []
    best: dict[str, float] = {}
    for left, top, right, bottom, score, cls_value in rows:
        if not all(math.isfinite(v) for v in (left, top, right, bottom, score, cls_value)):
            continue
        cls_idx = int(cls_value)
        if not 0 <= cls_idx < len(names):
            continue
        x1 = max(0.0, min(float(width), float(left)))
        y1 = max(0.0, min(float(height), float(top)))
        x2 = max(0.0, min(float(width), float(right)))
        y2 = max(0.0, min(float(height), float(bottom)))
        if not (x2 > x1 and y2 > y1):
            continue
        name = names[cls_idx]
        best[name] = max(best.get(name, 0.0), round(float(score), 4))
        if score >= conf:
            detections.append({
                "x1": round(x1, 1), "y1": round(y1, 1), "x2": round(x2, 1), "y2": round(y2, 1),
                "score": round(float(score), 4), "label": name, "class_id": cls_idx,
            })
    detections.sort(key=lambda item: item["score"], reverse=True)
    return detections, best


@dataclass(frozen=True)
class PromptSpec:
    """Classes to detect: by name (``mode="text"``) or by named boxes on a reference image."""

    reference_bgr: np.ndarray | None
    boxes: tuple[Box, ...]
    class_ids: tuple[int, ...]
    class_names: tuple[str, ...]
    model: str
    ref_size: tuple[int, int]
    mode: str = "visual"

    @property
    def label(self) -> str:
        return ", ".join(self.class_names)


def build_text_prompt(names: object, model: str) -> PromptSpec:
    """Validate a list of class names (or one comma-separated string); duplicates (any case) merge."""
    if isinstance(names, str):
        names = names.split(",")
    if not isinstance(names, (list, tuple)):
        raise ValueError("classes must be a list of class names.")
    seen: set[str] = set()
    unique: list[str] = []
    for raw in names:
        if not str(raw or "").strip():
            continue
        name = normalize_class_name(raw)
        if not ALLOWED_NAME.match(name):
            raise ValueError(f"'{name}': class names may use only letters, digits, spaces, hyphens and apostrophes.")
        if name.casefold() not in seen:
            seen.add(name.casefold())
            unique.append(name)
    if not unique:
        raise ValueError("Type at least one class name.")
    if len(unique) > MAX_TEXT_CLASSES:
        raise ValueError(f"Use at most {MAX_TEXT_CLASSES} class names.")
    return PromptSpec(None, (), (), tuple(unique), model, (0, 0), mode="text")


def build_prompt(
    reference_bgr: np.ndarray, width: int, height: int, entries: list[tuple[object, object]], model: str,
) -> PromptSpec:
    """Validate ``[(roi_xywh, class_name), ...]``; equal names (any case) share one class id."""
    if not entries:
        raise ValueError("Draw at least one box and name its class.")
    if len(entries) > MAX_BOXES:
        raise ValueError(f"Use at most {MAX_BOXES} boxes.")
    ids_by_key: dict[str, int] = {}
    names: list[str] = []
    boxes: list[Box] = []
    class_ids: list[int] = []
    for roi, raw_name in entries:
        if not isinstance(roi, (list, tuple)):
            raise ValueError("Each box must be [x, y, w, h].")
        name = normalize_class_name(raw_name)
        key = name.casefold()
        if key not in ids_by_key:
            if len(names) >= MAX_CLASSES:
                raise ValueError(f"Use at most {MAX_CLASSES} different classes.")
            ids_by_key[key] = len(names)
            names.append(name)
        boxes.append(roi_to_xyxy(list(roi), width, height))
        class_ids.append(ids_by_key[key])
    return PromptSpec(reference_bgr, tuple(boxes), tuple(class_ids), tuple(names), model, (width, height))


class Predictor(Protocol):
    def predict(self, **options: Any) -> list[Any]: ...


LoadModel = Callable[[Path, str], Predictor]
# (loaded model, class names) -> text positional embeddings for model.set_classes
TextEncoder = Callable[[Any, tuple[str, ...]], Any]


def _import_runtime() -> tuple[Any, Any, Any]:
    enforce_offline_env(ULTRALYTICS_CONFIG_DIR)
    import torch
    from ultralytics.models.yolo.model import YOLOE
    from ultralytics.models.yolo.yoloe.predict import YOLOEVPSegPredictor

    return torch, YOLOE, YOLOEVPSegPredictor


class YoloeEngine:
    """Thread-safe YOLOE text/visual-prompt engine; one loaded model at a time, nothing written to disk."""

    def __init__(
        self,
        assets_dir: Path,
        *,
        load_model: LoadModel | None = None,
        vp_predictor: Any = None,
        device: str | None = None,
        verify: Callable[[Path, str], Path] = verify_asset,
        text_encoder: TextEncoder | None = None,
    ) -> None:
        self.assets_dir = Path(assets_dir)
        self._load_model = load_model
        self._text_encoder = text_encoder or self._encode_text
        self._tpe_cache: dict[tuple[str, tuple[str, ...]], Any] = {}
        self._vp_predictor = vp_predictor
        self._device = device
        self._verify = verify
        self._lock = threading.RLock()
        self._runtime_lock = threading.Lock()
        self._model: Predictor | None = None
        self._encoded = False
        self.spec: PromptSpec | None = None
        self.runtime_state = "not loaded"
        self.runtime_error: str | None = None
        self.cuda_available: bool | None = None
        self.last_warmup_ms: float | None = None

    # --- runtime ---------------------------------------------------------------------------

    def ensure_runtime(self) -> None:
        """Import torch + Ultralytics offline (slow the first time) and pick the device."""
        # A separate lock: status() must stay responsive during the slow first import.
        with self._runtime_lock:
            if self._load_model is not None and self._vp_predictor is not None and self._device:
                self.runtime_state = "ready"
                return
            self.runtime_state = "loading"
            try:
                with GUARD.deny():
                    torch, yoloe_cls, vp = _import_runtime()
            except Exception as exc:
                self.runtime_state, self.runtime_error = "error", f"{type(exc).__name__}: {exc}"
                raise
            self.cuda_available = bool(torch.cuda.is_available())
            if self._device is None:
                self._device = "cuda:0" if self.cuda_available else "cpu"
            if self._vp_predictor is None:
                self._vp_predictor = vp
            if self._load_model is None:
                def load(path: Path, device: str) -> Predictor:
                    return yoloe_cls(str(path)).to(device)

                self._load_model = load
            self.runtime_state, self.runtime_error = "ready", None

    def preload_async(self) -> threading.Thread:
        def run() -> None:
            try:
                self.ensure_runtime()
            except Exception as exc:  # noqa: BLE001 - reported via status
                LOGGER.warning("YOLOE runtime unavailable: %s", exc)

        thread = threading.Thread(target=run, name="yoloe-preload", daemon=True)
        thread.start()
        return thread

    @property
    def device(self) -> str | None:
        return self._device

    # --- prompt ----------------------------------------------------------------------------

    def set_prompt(self, spec: PromptSpec) -> dict[str, Any]:
        """Verify + load the model and encode the visual prompt once (cached for later frames)."""
        if spec.model not in YOLOE_MODELS:
            raise ValueError(f"Model must be one of {', '.join(YOLOE_MODELS)}.")
        self.ensure_runtime()
        with self._lock:
            checkpoint = self._verify(self.assets_dir, spec.model)
            self._release_locked()
            before = GUARD.attempt_count
            t0 = time.perf_counter()
            with GUARD.deny():
                assert self._load_model is not None
                model = self._load_model(checkpoint, self._device or "cpu")
                if spec.mode == "text":
                    key = (spec.model, spec.class_names)
                    tpe = self._tpe_cache.get(key)
                    if tpe is None:
                        tpe = self._text_encoder(model, spec.class_names)
                        self._tpe_cache = {key: tpe}  # keep only the current class list
                    model.set_classes(list(spec.class_names), _to_device(tpe, self._device))
                else:
                    model.predict(
                        source=spec.reference_bgr,
                        refer_image=spec.reference_bgr,
                        predictor=self._vp_predictor,
                        visual_prompts={
                            "bboxes": np.array(spec.boxes, dtype=np.float32),
                            "cls": np.array(spec.class_ids, dtype=np.int64),
                        },
                        device=self._device, imgsz=IMAGE_SIZE, conf=MIN_CONF, verbose=False, save=False,
                    )
            if GUARD.attempt_count != before:
                raise RuntimeError("YOLOE attempted network access while loading; refusing the model.")
            self.last_warmup_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            self._model, self._encoded, self.spec = model, True, spec
            return {
                "model": spec.model, "device": self._device, "label": spec.label, "mode": spec.mode,
                "classes": list(spec.class_names), "boxes": len(spec.boxes),
                "ref_size": list(spec.ref_size), "warmup_ms": self.last_warmup_ms,
            }

    def set_default(self, spec: PromptSpec) -> None:
        """Keep ``spec`` as the classes to encode when Tab 1 runs, without loading anything now."""
        with self._lock:
            self._release_locked()
            self.spec = spec

    def _encode_text(self, model: Any, names: tuple[str, ...]) -> Any:
        """Local MobileCLIP2 text features -> the model's own text head (``get_tpe``)."""
        import torch
        from clip_tokenizer import load_tokenizer

        tokenizer = load_tokenizer(self._verify(self.assets_dir, CLIP_VOCAB))
        encoder_path = self._verify(self.assets_dir, TEXT_ENCODER)
        device = self._device or "cpu"
        tokens = torch.tensor(tokenizer.tokenize(list(names)), dtype=torch.int32, device=device)
        encoder = torch.jit.load(str(encoder_path), map_location=device)
        try:
            with torch.inference_mode():
                feats = encoder(tokens).float()
                tpe = model.model.model[-1].get_tpe(feats.reshape(1, len(names), -1))
            return tpe.detach().cpu()
        finally:
            del encoder  # ~250 MB: not kept on the GPU; embeddings are cached instead
            if device.startswith("cuda"):
                torch.cuda.empty_cache()

    def clear(self) -> None:
        with self._lock:
            self.spec = None
            self._release_locked()

    def release(self) -> None:
        """Free the loaded model (and GPU memory) but keep the prompt for later re-encoding."""
        with self._lock:
            self._release_locked()

    def _release_locked(self) -> None:
        had_model = self._model is not None
        self._model, self._encoded = None, False
        if had_model and self._device and self._device.startswith("cuda"):
            try:
                import torch

                torch.cuda.empty_cache()
            except Exception:  # noqa: BLE001 - best effort
                pass

    @property
    def loaded(self) -> bool:
        with self._lock:
            return self._model is not None and self._encoded

    def detect(self, frame_bgr: np.ndarray, width: int, height: int, conf: float) -> dict[str, Any]:
        with self._lock:
            if self._model is None or self.spec is None:
                raise RuntimeError("No target set.")
            before = GUARD.attempt_count
            t0 = time.perf_counter()
            with GUARD.deny():
                # Always predict at the floor so weaker matches can be reported as a hint;
                # the user threshold is applied in filter_rows.
                result = self._model.predict(
                    source=frame_bgr, device=self._device, imgsz=IMAGE_SIZE,
                    conf=MIN_CONF, verbose=False, save=False,
                )[0]
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            if GUARD.attempt_count != before:
                raise RuntimeError("YOLOE attempted network access during inference.")
            boxes = getattr(result, "boxes", None)
            rows = boxes.data.cpu().tolist() if boxes is not None else []
            names = self.spec.class_names
            detections, best = filter_rows(rows, width, height, conf, names)
            if self.spec.mode == "text":
                # Long vocabularies: only the strongest classes in this frame.
                top = sorted(best.items(), key=lambda item: item[1], reverse=True)[:HINT_CLASSES]
                hint = dict(top)
            else:
                hint = {name: best.get(name, 0.0) for name in names}
            return {
                "width": width, "height": height, "latency_ms": latency_ms,
                "detections": detections[:MAX_DETECTIONS], "best": hint,
            }

    def status(self) -> dict[str, Any]:
        # Lock-free snapshot: the engine lock is held for seconds while a prompt encodes, and the
        # UI polls this several times a second.
        spec, device = self.spec, self._device
        return {
            "runtime": self.runtime_state,
            "runtime_error": self.runtime_error,
            "device": device,
            "cuda_available": self.cuda_available,
            "cpu_fallback": device == "cpu" and self.cuda_available is False,
            "loaded": self._model is not None,
            "target": None if spec is None else {
                "model": spec.model, "mode": spec.mode, "label": spec.label, "classes": list(spec.class_names),
                "boxes": [
                    {"xyxy": [round(v, 1) for v in box], "class_id": cid, "label": spec.class_names[cid]}
                    for box, cid in zip(spec.boxes, spec.class_ids, strict=True)
                ],
                "ref_size": list(spec.ref_size),
            },
            "warmup_ms": self.last_warmup_ms,
        }


def _to_device(tensor: Any, device: str | None) -> Any:
    to = getattr(tensor, "to", None)
    return to(device) if callable(to) and device else tensor


class FrameSource(Protocol):
    def latest(self) -> Any: ...


class VisionRunner:
    """Runs YOLOE on the newest ESP32-CAM frame while Tab 1 is active (restartable)."""

    def __init__(
        self,
        engine: YoloeEngine,
        camera: FrameSource,
        *,
        decode: Callable[[bytes], tuple[np.ndarray, int, int]] = decode_image,
        clock: Callable[[], float] = time.monotonic,
        conf: float = DEFAULT_CONF,
    ) -> None:
        self.engine = engine
        self.camera = camera
        self._decode = decode
        self._clock = clock
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._stop.set()
        self._thread: threading.Thread | None = None
        self._conf = clamp_conf(conf)
        self._last: dict[str, Any] | None = None
        self._error: str | None = None
        self._state = "stopped"
        self._done: deque[float] = deque(maxlen=FPS_WINDOW)
        self.frames_scanned = 0

    @property
    def conf(self) -> float:
        with self._lock:
            return self._conf

    def set_conf(self, value: object) -> float:
        conf = clamp_conf(value)
        with self._lock:
            self._conf = conf
        return conf

    @property
    def running(self) -> bool:
        return not self._stop.is_set()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive() and not self._stop.is_set():
                return
            previous = self._thread
        if previous is not None:
            previous.join(timeout=JOIN_TIMEOUT)
        stop = threading.Event()
        with self._lock:
            self._stop = stop
            self._state = "idle"
            self._thread = threading.Thread(target=self._run, args=(stop,), name="yoloe-runner", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """Stop the inference loop and free the model (GPU); the prompt is kept."""
        with self._lock:
            self._stop.set()
            thread = self._thread
        self._wake.set()
        if thread is not None:
            thread.join(timeout=JOIN_TIMEOUT)
        self.engine.release()
        with self._lock:
            self._state = "stopped"
            self._last = None
            self._done.clear()

    def set_prompt(self, spec: PromptSpec) -> dict[str, Any]:
        if not self.running:
            raise RuntimeError("Activate Tab 1 (ESP32-CAM) before setting a target.")
        result = self.engine.set_prompt(spec)
        with self._lock:
            self._last, self._error = None, None
            self._done.clear()
        self._wake.set()
        return result

    def clear(self) -> None:
        self.engine.clear()
        with self._lock:
            self._last, self._error = None, None
            self._done.clear()

    def status(self) -> dict[str, Any]:
        with self._lock:
            done = list(self._done)
            fps = 0.0
            if len(done) >= 2 and done[-1] > done[0] and self._clock() - done[-1] < 2.0:
                fps = (len(done) - 1) / (done[-1] - done[0])
            return {
                "state": self._state,
                "conf": self._conf,
                "inference_fps": round(fps, 1),
                "frames_scanned": self.frames_scanned,
                "last": self._last,
                "error": self._error,
            }

    def _set_state(self, state: str, error: str | None = None) -> None:
        with self._lock:
            self._state, self._error = state, error

    def _run(self, stop: threading.Event) -> None:
        last_seq = -1
        while not stop.is_set():
            spec = self.engine.spec
            if spec is None:
                with self._lock:
                    self._state, self._error, self._last = "idle", None, None
                self._wake.wait(0.1)
                self._wake.clear()
                continue
            if not self.engine.loaded:
                # Tab 1 re-activated with a kept prompt: reload and re-encode it once.
                self._set_state("encoding")
                try:
                    self.engine.set_prompt(spec)
                except Exception as exc:  # noqa: BLE001 - reported to the UI
                    self._set_state("error", f"Encoding the classes failed: {exc}")
                    stop.wait(1.0)
                    continue
            frame = self.camera.latest()
            if frame is None or frame.seq == last_seq:
                self._set_state("waiting for frames" if frame is None else "running")
                stop.wait(0.01)
                continue
            last_seq = frame.seq
            try:
                bgr, width, height = self._decode(frame.jpeg)
                result = self.engine.detect(bgr, width, height, self.conf)
            except Exception as exc:  # noqa: BLE001 - keep the loop alive, report the fault
                if stop.is_set():
                    break
                self._set_state("error", f"{type(exc).__name__}: {exc}")
                stop.wait(0.2)
                continue
            now = self._clock()
            with self._lock:
                if stop.is_set():
                    break
                if self.engine.spec is not spec:
                    continue  # the target changed or was cleared while this frame ran
                self.frames_scanned += 1
                self._done.append(now)
                self._last = {**result, "frame_seq": frame.seq, "at": now}
                self._state, self._error = "running", None
