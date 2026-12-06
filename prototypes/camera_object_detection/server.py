"""PROTOTYPE (unqualified Fixture): photo matching + gesture driving server.

One local server that:
  1. matches a reference photo (YOLOE visual prompt) against the ESP32-CAM MJPEG stream,
  2. drives the car from laptop-webcam finger gestures (MediaPipe) over HC-05 BLE ASCII F/B/L/R/S,
  3. stops the car on a match and waits for a human Confirm or Reject.

This is not qualified: it makes no SM-2 or device-qualification claim, and it must not run at
the same time as the real backend (both would open the same webcam and Bluetooth device).

Run with:
    .\\.local-runtime\\venv\\Scripts\\python.exe prototypes\\camera_object_detection\\server.py --sim-car
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from typing import Any

import numpy as np
import torch
from PIL import Image
from ultralytics.models.yolo.model import YOLOE
from ultralytics.models.yolo.yoloe.predict import YOLOEVPSegPredictor

os.environ["YOLO_OFFLINE"] = "true"
os.environ["YOLO_AUTOINSTALL"] = "false"

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
for _path in (str(HERE), str(REPO_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from camera_stream import CameraStream  # noqa: E402
from gesture_drive import GestureDriver, SimulatedLink  # noqa: E402
from lan import validate_lan_http_url  # noqa: E402
from target_search import DetectionRunner, SearchController  # noqa: E402

ASSETS_DIR = Path(os.environ.get("LAF_YOLOE_ASSETS") or (REPO_ROOT / ".local-runtime" / "assets"))
ALLOWED_MODELS = ("yoloe-26s-seg.pt", "yoloe-26n-seg.pt")
DEFAULT_CAMERA_BASE = "http://192.168.1.152"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
MAX_JSON_BYTES = 12 * 1024 * 1024
PROTOTYPE_LABEL = "PROTOTYPE — unqualified Fixture (no device or SM-2 qualification claimed)"

_validate_lan_http_url = validate_lan_http_url

def _decode_image_bytes(raw: bytes) -> tuple[np.ndarray, int, int]:
    """Decode JPEG/PNG bytes into a BGR numpy array plus (width, height)."""
    with Image.open(BytesIO(raw)) as img:
        rgb = img.convert("RGB")
        width, height = rgb.size
        bgr = np.array(rgb)[:, :, ::-1].copy()
    return bgr, width, height


def _decode_base64_image(data_url: str) -> tuple[np.ndarray, int, int]:
    payload = data_url.split(",", 1)[1] if "," in data_url else data_url
    raw = base64.b64decode(payload)
    return _decode_image_bytes(raw)


def _fetch_esp32_capture(base_url: str) -> bytes:
    safe_base = _validate_lan_http_url(base_url)
    capture_url = f"{safe_base}/capture"
    req = urllib.request.Request(capture_url, method="GET")
    with urllib.request.urlopen(req, timeout=3.0) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Camera /capture returned HTTP {resp.status}")
        return bytes(resp.read())


class PrototypeYoloeEngine:
    """Thread-safe in-memory YOLOE visual-prompt engine (no disk persistence)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.device = "cuda:0" if torch.cuda.is_available() else "cpu"
        self.available_models = [
            name for name in ALLOWED_MODELS if (ASSETS_DIR / name).is_file()
        ]
        self.model_name: str | None = None
        self._model: Any = None
        self._ref_bgr: np.ndarray | None = None
        self._roi_xyxy: tuple[float, float, float, float] | None = None
        self._encoded = False
        self.prompt_label = "target"
        self.prompt_set = False

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "device": self.device,
                "cuda_available": torch.cuda.is_available(),
                "assets_dir": str(ASSETS_DIR),
                "available_models": self.available_models,
                "active_model": self.model_name or (self.available_models[0] if self.available_models else None),
                "prompt_set": self.prompt_set,
                "prompt_label": self.prompt_label,
                "prompt_roi": list(self._roi_xyxy) if self._roi_xyxy else None,
                "default_camera_base": DEFAULT_CAMERA_BASE,
            }

    def clear_prompt(self) -> None:
        with self._lock:
            self._model = None
            self.model_name = None
            self._ref_bgr = None
            self._roi_xyxy = None
            self._encoded = False
            self.prompt_set = False

    def set_prompt(
        self,
        *,
        image_data_url: str,
        roi_xywh: list[float],
        model_name: str,
        label: str,
    ) -> dict[str, Any]:
        if model_name not in self.available_models:
            raise ValueError(f"Model '{model_name}' not found in {ASSETS_DIR}")
        if len(roi_xywh) != 4:
            raise ValueError("ROI must be [x, y, w, h].")
        x, y, w, h = (float(v) for v in roi_xywh)
        if not (w > 2 and h > 2 and all(math.isfinite(v) for v in (x, y, w, h))):
            raise ValueError("Draw a valid box (width and height > 2 px) on the reference image.")

        ref_bgr, img_w, img_h = _decode_base64_image(image_data_url)
        x1 = max(0.0, min(float(img_w - 1), x))
        y1 = max(0.0, min(float(img_h - 1), y))
        x2 = max(x1 + 2.0, min(float(img_w), x + w))
        y2 = max(y1 + 2.0, min(float(img_h), y + h))
        roi_xyxy = (x1, y1, x2, y2)

        with self._lock:
            checkpoint = ASSETS_DIR / model_name
            model = YOLOE(str(checkpoint)).to(self.device)
            t0 = time.perf_counter()
            model.predict(
                source=ref_bgr,
                refer_image=ref_bgr,
                predictor=YOLOEVPSegPredictor,
                visual_prompts={
                    "bboxes": np.array([roi_xyxy], dtype=np.float32),
                    "cls": np.array([0]),
                },
                device=self.device,
                imgsz=640,
                conf=0.05,
                verbose=False,
                save=False,
            )
            warmup_ms = round((time.perf_counter() - t0) * 1000.0, 1)

            self._model = model
            self.model_name = model_name
            self._ref_bgr = ref_bgr
            self._roi_xyxy = roi_xyxy
            self._encoded = True
            self.prompt_label = (label or "target").strip()[:40] or "target"
            self.prompt_set = True

            return {
                "ok": True,
                "model": model_name,
                "device": self.device,
                "label": self.prompt_label,
                "ref_size": [img_w, img_h],
                "roi_xyxy": list(roi_xyxy),
                "warmup_ms": warmup_ms,
            }

    def detect(self, *, frame_bgr: np.ndarray, width: int, height: int, conf: float) -> dict[str, Any]:
        conf_clamped = max(0.05, min(0.95, float(conf)))
        with self._lock:
            if not self.prompt_set or self._model is None:
                raise RuntimeError("No target prompt set. Capture/upload a reference and draw an ROI box first.")

            t0 = time.perf_counter()
            if not self._encoded and self._ref_bgr is not None and self._roi_xyxy is not None:
                res = self._model.predict(
                    source=frame_bgr,
                    refer_image=self._ref_bgr,
                    predictor=YOLOEVPSegPredictor,
                    visual_prompts={
                        "bboxes": np.array([self._roi_xyxy], dtype=np.float32),
                        "cls": np.array([0]),
                    },
                    device=self.device,
                    imgsz=640,
                    conf=conf_clamped,
                    verbose=False,
                    save=False,
                )[0]
                self._encoded = True
            else:
                res = self._model.predict(
                    source=frame_bgr,
                    device=self.device,
                    imgsz=640,
                    conf=conf_clamped,
                    verbose=False,
                    save=False,
                )[0]
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)

            rows = res.boxes.data.cpu().tolist() if res.boxes is not None else []
            detections: list[dict[str, Any]] = []
            for left, top, right, bottom, score, cls_idx in rows:
                if cls_idx != 0 or not all(math.isfinite(v) for v in (left, top, right, bottom, score)):
                    continue
                if score < conf_clamped:
                    continue
                x1 = max(0.0, min(float(width), float(left)))
                y1 = max(0.0, min(float(height), float(top)))
                x2 = max(0.0, min(float(width), float(right)))
                y2 = max(0.0, min(float(height), float(bottom)))
                if x2 > x1 and y2 > y1:
                    detections.append({
                        "x1": round(x1, 1),
                        "y1": round(y1, 1),
                        "x2": round(x2, 1),
                        "y2": round(y2, 1),
                        "score": round(float(score), 4),
                        "label": self.prompt_label,
                    })
            detections.sort(key=lambda item: item["score"], reverse=True)
            return {
                "width": width,
                "height": height,
                "latency_ms": latency_ms,
                "device": self.device,
                "model": self.model_name,
                "label": self.prompt_label,
                "detections": detections,
            }


@dataclass(frozen=True)
class Settings:
    camera_url: str
    ble_address: str | None
    ble_name: str
    webcam_path: str | None
    sim_car: bool
    use_webcam: bool
    model: str
    match_conf: float
    consecutive: int
    port: int


class Runtime:
    """Owns the long-lived pieces: camera stream, search, detection, gestures and car link."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.stopping = threading.Event()
        self.camera = CameraStream(settings.camera_url)
        self.driver: GestureDriver | None = None
        self.controller = SearchController(
            match_conf=settings.match_conf,
            consecutive=settings.consecutive,
            on_halt=lambda cause: self.driver.halt(cause) if self.driver else None,
        )
        if settings.sim_car:
            self.link: Any = SimulatedLink()
        else:
            from backend.app.ble_terminal_link import BleTerminalCommandLink, ble_terminal_opener

            self.link = BleTerminalCommandLink(ble_terminal_opener(settings.ble_address, settings.ble_name))
        open_camera = open_recognizer = encode = None
        if settings.use_webcam:
            from backend.app import webcam

            webcam.warmup_native_imports()
            open_camera = lambda: webcam.open_windows_camera(  # noqa: E731
                webcam.resolve_default_windows_camera(settings.webcam_path),
            )
            open_recognizer = lambda: webcam.open_hand_landmarker(ASSETS_DIR)  # noqa: E731
            encode = webcam.encode_preview
        self.driver = GestureDriver(
            self.link, self.drive_allowed,
            open_camera=open_camera, open_recognizer=open_recognizer, encode=encode,
        )
        self.runner = DetectionRunner(ENGINE, self.camera, self.controller, _decode_image_bytes)
        self._proximity: tuple[float, int | None] | None = None

    def drive_blocked_reason(self) -> str | None:
        """Why gestures cannot drive right now, or None. A search needs a live robot camera."""
        if not self.controller.driving_allowed():
            return None  # not searching: not a fault, nothing to report
        if not self.camera.is_fresh():
            return "Robot camera stream is stale: driving is blocked until frames resume."
        return None

    def drive_allowed(self) -> bool:
        return self.controller.driving_allowed() and self.camera.is_fresh()

    def start(self) -> None:
        self.link.start()
        self.camera.start()
        self.runner.start()
        assert self.driver is not None
        self.driver.start()

    def close(self) -> None:
        self.stopping.set()
        if self.driver is not None:
            self.driver.close()  # revokes motion
        self.runner.close()
        self.camera.close()
        self.link.close()  # the link writes a final STOP on exit

    def _proximity_state(self) -> dict[str, Any] | None:
        take = getattr(self.link, "take_proximity", None)
        if callable(take):
            for sample in take():
                if sample is not None:
                    self._proximity = (time.monotonic(), sample.distance_mm)
        if self._proximity is None:
            return None
        at, mm = self._proximity
        return {"distance_mm": mm, "age_s": round(time.monotonic() - at, 1)}

    def state(self) -> dict[str, Any]:
        assert self.driver is not None
        link = self.link
        car: dict[str, Any] = {
            "mode": "simulated" if self.settings.sim_car else "ble_terminal",
            "ready": bool(link.probe()),
            "cause": link.cause,
            "output": link.output,
            "proximity": self._proximity_state(),
        }
        log = getattr(link, "log", None)
        if log is not None:
            car["log"] = [{"t": round(t, 2), "cmd": c} for t, c in list(log)[-12:]]
        return {
            "prototype": PROTOTYPE_LABEL,
            "drive_blocked": self.drive_blocked_reason(),
            "search": self.controller.snapshot(),
            "gesture": self.driver.status(),
            "car": car,
            "camera": self.camera.status(),
            "detection": self.runner.status(),
            "engine": ENGINE.status(),
        }

    def action(self, name: str) -> tuple[int, dict[str, Any]]:
        c = self.controller
        if name == "search/start":
            if not ENGINE.prompt_set:
                return HTTPStatus.CONFLICT, {"error": "Set a reference photo and box first."}
            ok = c.start()
        elif name == "search/pause":
            ok = c.pause()
        elif name == "search/resume":
            ok = c.resume()
        elif name == "search/stop":
            c.stop()
            ok = True
        elif name == "candidate/confirm":
            ok = c.confirm()
        elif name == "candidate/reject":
            ok = c.reject()
        elif name == "estop":
            c.emergency_stop()
            ok = True
        else:
            return HTTPStatus.NOT_FOUND, {"error": "Not found"}
        if not ok:
            return HTTPStatus.CONFLICT, {"error": f"'{name}' is not valid in state '{c.state}'."}
        return HTTPStatus.OK, {"ok": True, "state": c.state}


ENGINE = PrototypeYoloeEngine()
RUNTIME: Runtime | None = None
STREAM_BOUNDARY = "frame"
STREAM_KEEPALIVE_SECONDS = 1.0


class PrototypeHandler(BaseHTTPRequestHandler):
    """HTTP handler serving the prototype UI and local endpoints (127.0.0.1 only)."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    @property
    def runtime(self) -> Runtime:
        assert RUNTIME is not None
        return RUNTIME

    def _origin_ok(self) -> bool:
        """Reject DNS-rebinding and cross-site requests: only this page may call the API."""
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if self.headers.get("Host", "") not in hosts:
            return False
        origin = self.headers.get("Origin")
        return origin is None or origin in {f"http://{h}" for h in hosts}

    def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")  # tell the client not to reuse this socket
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        self._send_bytes(status, "application/json; charset=utf-8", json.dumps(payload).encode("utf-8"))

    def _consume_body(self) -> None:
        """Read the whole request body up front so no error path leaves bytes on a kept-alive socket."""
        self._body: bytes | None = b""
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if length < 0 or length > MAX_JSON_BYTES:
            self._body = None
            self.close_connection = True  # unread body: do not reuse this connection
        elif length:
            self._body = self.rfile.read(length)

    def _read_json(self) -> dict[str, Any]:
        if not self._body:
            raise ValueError("Invalid or oversized JSON request body.")
        parsed = json.loads(self._body.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("Expected JSON object.")
        return parsed

    def _stream_mjpeg(self, next_frame: Any) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={STREAM_BOUNDARY}")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        last = 0
        last_write = time.monotonic()
        try:
            while not self.runtime.stopping.is_set():
                item = next_frame(last)
                if item is None:
                    time.sleep(0.03)
                    if time.monotonic() - last_write >= STREAM_KEEPALIVE_SECONDS:
                        self.wfile.write(b"\r\n")  # raises OSError once the browser has gone away
                        last_write = time.monotonic()
                    continue
                last, jpeg = item
                self.wfile.write(
                    f"--{STREAM_BOUNDARY}\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpeg)}\r\n\r\n".encode(),
                )
                self.wfile.write(jpeg)
                last_write = time.monotonic()
                self.wfile.write(b"\r\n")
        except OSError:
            return  # the browser closed the stream

    def do_GET(self) -> None:
        if not self._origin_ok():
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden host or origin."})
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path == "/":
            self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", (HERE / "index.html").read_bytes())
        elif path == "/api/health":
            self._send_json(HTTPStatus.OK, {**ENGINE.status(), "default_camera_base": self.runtime.settings.camera_url})
        elif path == "/api/state":
            self._send_json(HTTPStatus.OK, self.runtime.state())
        elif path == "/api/robot.jpg":
            frame = self.runtime.camera.latest()
            if frame is None:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": "No camera frame yet."})
            else:
                self._send_bytes(HTTPStatus.OK, "image/jpeg", frame.jpeg)
        elif path == "/api/robot.mjpg":
            def robot(last: int) -> tuple[int, bytes] | None:
                frame = self.runtime.camera.latest()
                return (frame.seq, frame.jpeg) if frame and frame.seq != last else None

            self._stream_mjpeg(robot)
        elif path == "/api/webcam.mjpg":
            def webcam(last: int) -> tuple[int, bytes] | None:
                preview = self.runtime.driver.preview() if self.runtime.driver else None
                return preview if preview and preview[0] != last else None

            self._stream_mjpeg(webcam)
        elif path == "/api/evidence.jpg":
            evidence = self.runtime.controller.evidence()
            if evidence is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "No evidence yet."})
            else:
                self._send_bytes(HTTPStatus.OK, "image/jpeg", evidence)
        elif path == "/api/snapshot":
            base_url = (urllib.parse.parse_qs(parsed.query).get("base_url") or [DEFAULT_CAMERA_BASE])[0]
            try:
                jpeg = _fetch_esp32_capture(base_url)
            except (ValueError, RuntimeError, urllib.error.URLError, OSError) as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(exc)})
                return
            self._send_bytes(HTTPStatus.OK, "image/jpeg", jpeg)
        else:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:
        self._consume_body()
        if not self._origin_ok():
            self.close_connection = True
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden host or origin."})
            return
        path = urllib.parse.urlsplit(self.path).path
        if path == "/api/prompt/clear":
            self.runtime.controller.stop()
            ENGINE.clear_prompt()
            self._send_json(HTTPStatus.OK, {"ok": True, **ENGINE.status()})
        elif path == "/api/prompt":
            try:
                body = self._read_json()
                result = ENGINE.set_prompt(
                    image_data_url=str(body.get("image_base64") or ""),
                    roi_xywh=list(body.get("roi") or []),
                    model_name=str(body.get("model") or self.runtime.settings.model),
                    label=str(body.get("label") or "target"),
                )
                self.runtime.controller.stop()  # the target changed: end the old search only on success
                self.runtime.controller.label = ENGINE.prompt_label
            except Exception as exc:  # noqa: BLE001 - report any validation/model error to the UI
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, result)
        elif path == "/api/camera":
            try:
                body = self._read_json()
                url = self.runtime.camera.configure(str(body.get("base_url") or ""))
            except Exception as exc:  # noqa: BLE001
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "stream_url": url})
        elif path == "/api/detect":
            try:
                body = self._read_json()
                conf = float(body.get("conf", 0.25))
                img_b64 = body.get("image_base64")
                if isinstance(img_b64, str) and img_b64.strip():
                    frame_bgr, w, h = _decode_base64_image(img_b64)
                else:
                    frame_bgr, w, h = _decode_image_bytes(
                        _fetch_esp32_capture(str(body.get("base_url") or DEFAULT_CAMERA_BASE)),
                    )
                result = ENGINE.detect(frame_bgr=frame_bgr, width=w, height=h, conf=conf)
            except RuntimeError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                return
            except Exception as exc:  # noqa: BLE001
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, result)
        elif path.startswith("/api/") and path[5:] in (
            "search/start", "search/pause", "search/resume", "search/stop",
            "candidate/confirm", "candidate/reject", "estop",
        ):
            status, payload = self.runtime.action(path[5:])
            self._send_json(status, payload)
        else:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})


class PrototypeServer(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets a second server bind a port that is already listening, so two
    # prototypes would silently share it. Keep it off so a busy port fails loudly.
    allow_reuse_address = False
    daemon_threads = True


def parse_args(argv: list[str] | None = None) -> Settings:
    parser = argparse.ArgumentParser(description="PROTOTYPE photo matching + gesture driving server.")
    parser.add_argument("--camera-url", default=os.environ.get("LAF_PROTOTYPE_CAMERA_URL", DEFAULT_CAMERA_BASE),
                        help="ESP32-CAM base URL (stream is read from :81/stream) or an explicit stream URL.")
    parser.add_argument("--ble-address", default=os.environ.get("LAF_BLE_TERMINAL_ADDRESS"),
                        help="HC-05 BLE address (default: find the device by name).")
    parser.add_argument("--ble-name", default=os.environ.get("LAF_BLE_TERMINAL_NAME", "HC-05"))
    parser.add_argument("--webcam-path", default=os.environ.get("LAF_WEBCAM_DEVICE_PATH"),
                        help="DirectShow device path (default: the integrated camera).")
    parser.add_argument("--sim-car", action="store_true", help="Simulate the car; no Bluetooth hardware.")
    parser.add_argument("--no-webcam", action="store_true", help="Disable gesture input (matching only).")
    parser.add_argument("--model", default=ALLOWED_MODELS[0], choices=ALLOWED_MODELS)
    parser.add_argument("--match-conf", type=float, default=0.45, help="Score needed to raise a candidate.")
    parser.add_argument("--consecutive", type=int, default=3, help="Consecutive frames needed for a candidate.")
    parser.add_argument("--port", type=int, default=int(os.environ.get("LAF_PROTOTYPE_PORT") or DEFAULT_PORT))
    args = parser.parse_args(argv)
    return Settings(
        camera_url=args.camera_url, ble_address=args.ble_address, ble_name=args.ble_name,
        webcam_path=args.webcam_path, sim_car=args.sim_car, use_webcam=not args.no_webcam,
        model=args.model, match_conf=max(0.05, min(0.95, args.match_conf)),
        consecutive=max(1, args.consecutive), port=args.port,
    )


def _backend_running() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", 8000), timeout=0.2):
            return True
    except OSError:
        return False


def main(argv: list[str] | None = None) -> None:
    global RUNTIME
    settings = parse_args(argv)
    print(PROTOTYPE_LABEL)
    if _backend_running():
        print("WARNING: something is listening on 127.0.0.1:8000 (the real backend?). It may own the "
              "webcam and HC-05; stop it first or this prototype will conflict.")
    try:
        server = PrototypeServer((DEFAULT_HOST, settings.port), PrototypeHandler)
    except OSError as exc:
        raise SystemExit(
            f"Cannot listen on {DEFAULT_HOST}:{settings.port} ({exc}). Another server (for example an older "
            f"prototype) is using that port; stop it or pass --port <free port>.",
        ) from exc
    RUNTIME = Runtime(settings)
    print(f"Server: http://{DEFAULT_HOST}:{settings.port}/  (car: "
          f"{'SIMULATED' if settings.sim_car else 'HC-05 BLE'}, gestures: {'on' if settings.use_webcam else 'off'})")
    print(f"YOLOE device={ENGINE.device} models={ENGINE.available_models} camera={settings.camera_url}")
    RUNTIME.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        print("Shutting down; sending STOP to the car...")
        RUNTIME.close()
        server.server_close()


if __name__ == "__main__":
    main()
