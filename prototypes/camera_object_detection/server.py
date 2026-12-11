"""PROTOTYPE — unqualified Fixture: two-tab local server on real hardware, strictly offline.

Tab 1 ("vision"):  ESP32-CAM (OV2640) over LAN HTTP (``:81/stream`` + ``/capture``) with local
                   YOLOE detection of named classes (``yoloe-26s-seg.pt`` default, ``yoloe-26n-seg.pt``):
                   a default class list by name via the local text encoder, or named example boxes.
Tab 2 ("gestures"): laptop DirectShow webcam + local MediaPipe Hand Landmarker emitting direct
                   stabilized signals 1/2/3/4 and 0/STOP to this UI only (no BLE / Serial output).

Only the active tab's camera and inference loop run (``POST /api/tab``). There is no simulated
camera, car or gesture input. Nothing here claims device or SM-2 qualification, and it must not
run at the same time as the real backend (both would open the same webcam).

Run with ``prototypes\\camera_object_detection\\run.ps1`` or:
    .\\.local-runtime\\venv\\Scripts\\python.exe prototypes\\camera_object_detection\\server.py
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import logging
import os
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
for _path in (str(HERE), str(REPO_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from local_assets import (  # noqa: E402
    DEFAULT_MODEL,
    HAND_LANDMARKER,
    TEXT_ASSETS,
    YOLOE_MODELS,
    AssetStatus,
    check_assets,
    default_assets_dir,
    enforce_offline_env,
)

enforce_offline_env()  # before anything can import ultralytics

from camera_stream import CameraStream  # noqa: E402
from car_link import CarLink, CarNotConnectedError  # noqa: E402
from lan import capture_url_for  # noqa: E402

LOGGER = logging.getLogger("prototype")

PROTOTYPE_LABEL = "PROTOTYPE — unqualified Fixture (no device or SM-2 qualification claimed)"
DEFAULT_CAMERA_URL = "http://192.168.1.152"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
TABS = ("vision", "gestures")
MAX_JSON_BYTES = 12 * 1024 * 1024
MAX_CAPTURE_BYTES = 2 * 1024 * 1024
CAPTURE_TIMEOUT = 4.0
SNAPSHOT_MAX_AGE = 5.0  # a weak ESP32-CAM link can deliver well under 1 fps
STREAM_BOUNDARY = "frame"
STREAM_KEEPALIVE_SECONDS = 1.0
SSE_KEEPALIVE_SECONDS = 1.0


@dataclass(frozen=True)
class Settings:
    camera_url: str
    port: int
    webcam_path: str | None
    default_tab: str
    assets_dir: Path
    model: str
    ble_address: str | None = None
    ble_name: str = "HC-05"
    no_car: bool = False


def fetch_capture(base_url: str, *, opener: Callable[..., Any] = urllib.request.urlopen) -> bytes:
    """Fetch one JPEG from the ESP32-CAM ``/capture`` endpoint (LAN-validated)."""
    url = capture_url_for(base_url)
    with opener(urllib.request.Request(url, method="GET"), timeout=CAPTURE_TIMEOUT) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Camera /capture returned HTTP {resp.status}")
        data = bytes(resp.read(MAX_CAPTURE_BYTES + 1))
    if len(data) > MAX_CAPTURE_BYTES or not data.startswith(b"\xff\xd8"):
        raise RuntimeError("Camera /capture did not return a JPEG image.")
    return data


def decode_data_url(data_url: str) -> bytes:
    payload = data_url.split(",", 1)[1] if data_url.startswith("data:") and "," in data_url else data_url
    try:
        return base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Reference image must be a base64 JPEG/PNG data URL.") from exc


class Runtime:
    """Owns the hardware pieces and guarantees only the active tab's camera + inference run."""

    def __init__(
        self,
        settings: Settings,
        *,
        camera: Any,
        engine: Any,
        runner: Any,
        gestures: Any,
        assets: dict[str, AssetStatus],
        car: Any = None,
        capture: Callable[[str], bytes] = fetch_capture,
        webcam_info: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.settings = settings
        self.camera, self.engine, self.runner, self.gestures = camera, engine, runner, gestures
        self.car = car if car is not None else CarLink(enabled=False)
        self.assets = assets
        self._capture = capture
        self._webcam_info = webcam_info
        self.stopping = threading.Event()
        self._tab_lock = threading.Lock()
        self.active_tab: str | None = None
        self.switching = False
        self.last_switch: dict[str, Any] | None = None

    def start(self) -> None:
        self.car.start()

    # --- tab lifecycle ---------------------------------------------------------------------

    def _stop_tab(self, tab: str | None) -> None:
        if tab == "vision":
            self.car.stop("TabSwitched")
            self.runner.stop()  # also frees the YOLOE model / GPU memory
            self.camera.stop()  # closes the ESP32-CAM :81/stream connection
        elif tab == "gestures":
            self.gestures.stop()  # joins DirectShow threads (>= 1.5 s), emits a final STOP

    def _start_tab(self, tab: str) -> None:
        if tab == "vision":
            self.camera.start()
            self.runner.start()
        else:
            self.gestures.start()

    def activate(self, tab: str) -> dict[str, Any]:
        if tab not in TABS:
            raise ValueError(f"tab must be one of {', '.join(TABS)}")
        with self._tab_lock:
            if self.stopping.is_set():
                raise RuntimeError("Server is shutting down.")
            previous = self.active_tab
            if previous == tab:
                return {"active_tab": tab, "changed": False, "stopped": None, "stop_ms": 0.0}
            self.switching = True
            try:
                t0 = time.perf_counter()
                self._stop_tab(previous)
                stop_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                self.active_tab = None
                self._start_tab(tab)
                self.active_tab = tab
            finally:
                self.switching = False
            self.last_switch = {"from": previous, "to": tab, "stop_ms": stop_ms, "at": time.time()}
            LOGGER.info("Active tab: %s (stopped %s in %.0f ms)", tab, previous or "nothing", stop_ms)
            return {"active_tab": tab, "changed": True, "stopped": previous, "stop_ms": stop_ms}

    def shutdown(self) -> None:
        with self._tab_lock:
            self.stopping.set()
            previous, self.active_tab = self.active_tab, None
            self._stop_tab(previous)
        self.car.close()

    def require_vision(self) -> None:
        if self.active_tab != "vision":
            raise PermissionError("Switch to Tab 1 (ESP32-CAM + YOLOE) first.")

    # --- vision ----------------------------------------------------------------------------

    def snapshot(self) -> tuple[bytes, str]:
        """A live ESP32-CAM frame: the newest stream frame, else a fresh ``/capture``."""
        self.require_vision()
        frame = self.camera.latest()
        if frame is not None and self.camera.is_fresh(SNAPSHOT_MAX_AGE):
            return frame.jpeg, "stream"
        try:
            return self._capture(self.settings.camera_url if self.camera.url is None else self.camera.url), "capture"
        except (ValueError, RuntimeError, OSError):
            # Many ESP32-CAM builds serve /capture poorly while streaming; any stream frame beats none.
            frame = self.camera.latest()
            if frame is None:
                raise
            return frame.jpeg, "stream"

    @property
    def text_ready(self) -> bool:
        """The local text encoder + tokenizer vocabulary passed size + SHA-256 checks."""
        return all(self.assets.get(name) is not None and self.assets[name].ok for name in TEXT_ASSETS)

    def state(self) -> dict[str, Any]:
        webcam: dict[str, Any] = {"path": self.settings.webcam_path}
        if self._webcam_info is not None:
            webcam = self._webcam_info()
        return {
            "prototype": PROTOTYPE_LABEL,
            "active_tab": self.active_tab,
            "switching": self.switching,
            "last_switch": self.last_switch,
            "assets": {name: status.as_dict() for name, status in self.assets.items()},
            "models": [m for m in YOLOE_MODELS if self.assets.get(m) and self.assets[m].ok],
            "default_model": self.settings.model,
            "text_ready": self.text_ready,
            "default_classes": list(_default_classes()),
            "offline": {"YOLO_OFFLINE": os.environ.get("YOLO_OFFLINE"),
                        "YOLO_AUTOINSTALL": os.environ.get("YOLO_AUTOINSTALL")},
            "vision": {
                "camera": self.camera.status(),
                "capture_url": _safe_capture_url(self.camera.url or self.settings.camera_url),
                "engine": self.engine.status(),
                "runner": self.runner.status(),
            },
            "gestures": {**self.gestures.status(), "webcam": webcam},
            "car": self.car.status(),
        }


_PLACEHOLDER: list[bytes] = []


def placeholder_jpeg() -> bytes:
    """A small dark 'waiting for camera' JPEG sent before the first real frame."""
    if not _PLACEHOLDER:
        from PIL import Image

        buf = BytesIO()
        Image.new("RGB", (320, 240), (5, 8, 12)).save(buf, "JPEG", quality=60)
        _PLACEHOLDER.append(buf.getvalue())
    return _PLACEHOLDER[0]


def _safe_capture_url(url: str) -> str | None:
    try:
        return capture_url_for(url)
    except ValueError:
        return None


RUNTIME: Runtime | None = None


class PrototypeHandler(BaseHTTPRequestHandler):
    """Serves the UI and local API on 127.0.0.1 only."""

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

    def _send_bytes(self, status: int, content_type: str, body: bytes, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        self._send_bytes(status, "application/json; charset=utf-8", json.dumps(payload).encode("utf-8"))

    def _consume_body(self) -> None:
        """Read the body up front so no error path leaves bytes on a kept-alive socket."""
        self._body: bytes | None = b""
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if length < 0 or length > MAX_JSON_BYTES:
            self._body = None
            self.close_connection = True
        elif length:
            self._body = self.rfile.read(length)

    def _read_json(self) -> dict[str, Any]:
        if self._body is None:
            raise ValueError("Invalid or oversized request body.")
        if not self._body:
            return {}
        parsed = json.loads(self._body.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("Expected a JSON object.")
        return parsed

    # --- streaming -------------------------------------------------------------------------

    def _stream_mjpeg(self, next_frame: Callable[[int], tuple[int, bytes] | None]) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={STREAM_BOUNDARY}")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        def write_part(jpeg: bytes) -> None:
            self.wfile.write(
                f"--{STREAM_BOUNDARY}\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpeg)}\r\n\r\n".encode()
                + jpeg + b"\r\n",
            )
            self.wfile.flush()

        last = 0
        shown = placeholder_jpeg()
        stopping = self.runtime.stopping  # bound once: this long-lived stream must not re-read the global
        try:
            # Browsers mark an <img> broken when a multipart stream starts without a part, so a
            # valid placeholder goes first; while idle the last image is repeated as a keep-alive
            # (which also raises OSError once the browser has gone away).
            write_part(shown)
            last_write = time.monotonic()
            while not stopping.is_set():
                item = next_frame(last)
                if item is None:
                    time.sleep(0.02)
                    if time.monotonic() - last_write >= STREAM_KEEPALIVE_SECONDS:
                        write_part(shown)
                        last_write = time.monotonic()
                    continue
                last, shown = item
                write_part(shown)
                last_write = time.monotonic()
        except OSError:
            return

    def _stream_events(self, after: int) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        rt = self.runtime  # bound once: this long-lived stream must not re-read the global
        worker = rt.gestures
        try:
            status = worker.status()
            hello = {"signal": status["signal"], "name": status["name"], "label": status["label"]}
            self.wfile.write(f"retry: 1000\nevent: hello\ndata: {json.dumps(hello)}\n\n".encode())
            self.wfile.flush()
            while not rt.stopping.is_set():
                events = worker.wait_events(after, SSE_KEEPALIVE_SECONDS)
                if not events:
                    self.wfile.write(b": keep-alive\n\n")
                for event in events:
                    after = max(after, event.id)
                    self.wfile.write(f"id: {event.id}\nevent: signal\ndata: {json.dumps(event.as_dict())}\n\n".encode())
                self.wfile.flush()
        except OSError:
            return

    # --- routes ----------------------------------------------------------------------------

    def do_GET(self) -> None:
        if not self._origin_ok():
            self.close_connection = True
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden host or origin."})
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        rt = self.runtime
        if path in ("/", "/index.html"):
            self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", (HERE / "index.html").read_bytes())
        elif path == "/api/status":
            self._send_json(HTTPStatus.OK, rt.state())
        elif path == "/stream/robot":
            def robot(last: int) -> tuple[int, bytes] | None:
                frame = rt.camera.latest() if rt.active_tab == "vision" else None
                return (frame.seq, frame.jpeg) if frame and frame.seq != last else None

            self._stream_mjpeg(robot)
        elif path == "/stream/webcam":
            def webcam(last: int) -> tuple[int, bytes] | None:
                preview = rt.gestures.preview() if rt.active_tab == "gestures" else None
                return preview if preview and preview[0] != last else None

            self._stream_mjpeg(webcam)
        elif path == "/api/vision/snapshot":
            try:
                jpeg, source = rt.snapshot()
            except PermissionError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                return
            except (ValueError, RuntimeError, urllib.error.URLError, OSError) as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": f"No live ESP32-CAM frame: {exc}"})
                return
            self._send_bytes(HTTPStatus.OK, "image/jpeg", jpeg, {"X-Snapshot-Source": source})
        elif path == "/api/gestures/events":
            query = urllib.parse.parse_qs(parsed.query)
            raw = self.headers.get("Last-Event-ID") or (query.get("after") or ["0"])[0]
            try:
                after = max(0, int(raw))
            except ValueError:
                after = 0
            self._stream_events(after)
        else:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:
        self._consume_body()
        if not self._origin_ok():
            self.close_connection = True
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden host or origin."})
            return
        path = urllib.parse.urlsplit(self.path).path
        rt = self.runtime
        try:
            body = self._read_json()
        except (ValueError, UnicodeDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        try:
            if path == "/api/tab":
                result = rt.activate(str(body.get("tab") or ""))
                self._send_json(HTTPStatus.OK, {**result, "status": rt.state()})
            elif path == "/api/vision/camera":
                url = rt.camera.configure(str(body.get("base_url") or ""))
                self._send_json(HTTPStatus.OK, {"ok": True, "stream_url": url,
                                                "capture_url": _safe_capture_url(url)})
            elif path == "/api/vision/target":
                rt.require_vision()
                result = self._set_target(body)
                self._send_json(HTTPStatus.OK, {"ok": True, **result})
            elif path == "/api/vision/target/clear":
                rt.runner.clear()
                self._send_json(HTTPStatus.OK, {"ok": True})
            elif path == "/api/vision/settings":
                conf = rt.runner.set_conf(body.get("conf"))
                self._send_json(HTTPStatus.OK, {"ok": True, "conf": conf})
            elif path == "/api/gestures/events/clear":
                last = rt.gestures.clear_events()
                self._send_json(HTTPStatus.OK, {"ok": True, "last_event_id": last})
            elif path == "/api/car/command":
                direction = str(body.get("direction") or "").strip().lower()
                if direction == "stop":
                    reason = str(body.get("reason") or "OperatorStop")
                    self._send_json(HTTPStatus.OK, {"ok": True, "car": rt.car.stop(reason)})
                elif direction in ("forward", "backward", "left", "right"):
                    rt.require_vision()
                    reason = str(body.get("reason") or "OperatorDrive")
                    self._send_json(HTTPStatus.OK, {"ok": True, "car": rt.car.drive(direction, reason=reason)})
                else:
                    raise ValueError("direction must be one of forward, backward, left, right, stop.")
            elif path == "/api/car/stop":
                reason = str(body.get("reason") or "OperatorStop")
                self._send_json(HTTPStatus.OK, {"ok": True, "car": rt.car.stop(reason)})
            elif path == "/api/car/connect":
                self._send_json(HTTPStatus.OK, {"ok": True, "car": rt.car.connect()})
            elif path == "/api/car/disconnect":
                self._send_json(HTTPStatus.OK, {"ok": True, "car": rt.car.disconnect()})
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
        except CarNotConnectedError as exc:
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc)})
        except PermissionError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001 - report model/runtime errors to the UI
            LOGGER.warning("POST %s failed: %s", path, exc)
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(exc).__name__}: {exc}"})

    def _set_target(self, body: dict[str, Any]) -> dict[str, Any]:
        """Text body: ``classes: ["cup", ...]`` (or a comma-separated string), ``model``, optional ``conf``.

        Visual body: ``image_base64``, ``boxes: [{"roi": [x, y, w, h], "label": "<class>"}, ...]``,
        ``model``, optional ``conf``. A single ``roi`` + ``label`` is accepted as one box.
        """
        from vision_runner import (
            build_prompt,
            build_text_prompt,
            clamp_conf,
            decode_image,
        )

        rt = self.runtime
        model = str(body.get("model") or rt.settings.model)
        if model not in YOLOE_MODELS:
            raise ValueError(f"Model must be one of {', '.join(YOLOE_MODELS)}.")
        status = rt.assets.get(model)
        if status is None or not status.ok:
            raise ValueError(f"{model} is not available: {status.error if status else 'unknown asset'}")
        if body.get("mode") == "text" or "classes" in body:
            if not rt.text_ready:
                raise ValueError("Class names need the local text encoder (mobileclip2_b.ts) and "
                                 "bpe_simple_vocab_16e6.txt.gz in .local-runtime/assets; see the README.")
            spec = build_text_prompt(body.get("classes"), model)
        else:
            try:
                ref_bgr, width, height = decode_image(decode_data_url(str(body.get("image_base64") or "")))
            except OSError as exc:  # PIL.UnidentifiedImageError and friends
                raise ValueError("The reference must be a readable JPEG or PNG image.") from exc
            raw_boxes = body.get("boxes")
            if raw_boxes is None and "roi" in body:
                raw_boxes = [{"roi": body.get("roi"), "label": body.get("label") or "target"}]
            if not isinstance(raw_boxes, list) or not all(isinstance(b, dict) for b in raw_boxes):
                raise ValueError("boxes must be a list of {roi: [x, y, w, h], label: class name}.")
            entries = [(b.get("roi"), b.get("label")) for b in raw_boxes]
            spec = build_prompt(ref_bgr, width, height, entries, model)
        conf = clamp_conf(body["conf"]) if "conf" in body else None
        if conf is not None:
            rt.runner.set_conf(conf)
        try:
            return rt.runner.set_prompt(spec)
        except RuntimeError as exc:
            if "Activate Tab 1" in str(exc):
                raise PermissionError(str(exc)) from exc
            raise


class PrototypeServer(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets a second server bind a listening port; keep it off so a busy
    # port fails loudly.
    allow_reuse_address = False
    daemon_threads = True


def parse_args(argv: list[str] | None = None) -> Settings:
    parser = argparse.ArgumentParser(description=PROTOTYPE_LABEL)
    parser.add_argument("--camera-url", default=os.environ.get("LAF_PROTOTYPE_CAMERA_URL", DEFAULT_CAMERA_URL),
                        help="ESP32-CAM base URL (stream from :81/stream, frames from /capture) or a stream URL.")
    parser.add_argument("--port", type=int, default=int(os.environ.get("LAF_PROTOTYPE_PORT") or DEFAULT_PORT))
    parser.add_argument("--webcam-path", default=os.environ.get("LAF_WEBCAM_DEVICE_PATH"),
                        help="Exact DirectShow device path (default: the single/integrated camera).")
    parser.add_argument("--default-tab", choices=TABS, default="vision")
    parser.add_argument("--assets-dir", type=Path, default=default_assets_dir())
    parser.add_argument("--model", choices=YOLOE_MODELS, default=DEFAULT_MODEL)
    parser.add_argument("--ble-address", default=os.environ.get("LAF_BLE_TERMINAL_ADDRESS"),
                        help="HC-05 BLE MAC address (default: resolve by --ble-name).")
    parser.add_argument("--ble-name", default=os.environ.get("LAF_BLE_TERMINAL_NAME") or "HC-05",
                        help="Paired HC-05 BLE device name (default: HC-05).")
    parser.add_argument("--no-car", action="store_true",
                        help="Disable wireless HC-05 BLE car control.")
    args = parser.parse_args(argv)
    return Settings(camera_url=args.camera_url, port=args.port, webcam_path=args.webcam_path,
                    default_tab=args.default_tab, assets_dir=args.assets_dir, model=args.model,
                    ble_address=args.ble_address, ble_name=args.ble_name, no_car=args.no_car)


def build_runtime(settings: Settings, assets: dict[str, AssetStatus]) -> Runtime:
    """Wire the real hardware: ESP32-CAM stream, YOLOE engine, DirectShow webcam + landmarker."""
    from gesture_signals import GestureSignalWorker
    from local_assets import verify_asset
    from vision_runner import VisionRunner, YoloeEngine

    from backend.app import webcam

    webcam.warmup_native_imports()  # finish the OpenCV bootstrap before worker threads start
    camera = CameraStream(settings.camera_url)
    engine = YoloeEngine(settings.assets_dir)
    runner = VisionRunner(engine, camera)
    selected: dict[str, Any] = {"path": settings.webcam_path, "devices": [], "error": None}

    def open_camera() -> Any:
        path = webcam.resolve_default_windows_camera(settings.webcam_path)
        selected["path"] = path
        if not path:
            raise OSError("No unambiguous DirectShow webcam; pass -WebcamPath with the exact device path.")
        return webcam.open_windows_camera(path)

    def open_recognizer() -> Any:
        verify_asset(settings.assets_dir, HAND_LANDMARKER)
        return webcam.open_hand_landmarker(settings.assets_dir)

    def webcam_info() -> dict[str, Any]:
        return dict(selected)

    try:
        selected["devices"] = [{"index": i, "name": name, "path": path} for i, name, path in webcam.directshow_devices()]
    except Exception as exc:  # noqa: BLE001 - reported in the UI
        selected["error"] = str(exc)
    gestures = GestureSignalWorker(open_camera, open_recognizer, webcam.encode_preview)
    car = CarLink(enabled=not settings.no_car, ble_address=settings.ble_address, ble_name=settings.ble_name)
    runtime = Runtime(settings, camera=camera, engine=engine, runner=runner, gestures=gestures,
                      assets=assets, car=car, webcam_info=webcam_info)
    install_default_classes(runtime)
    return runtime


def _default_classes() -> tuple[str, ...]:
    from vision_runner import DEFAULT_CLASSES

    return DEFAULT_CLASSES


def install_default_classes(runtime: Runtime) -> bool:
    """Detect the default class list as soon as Tab 1 runs (when the text assets are present)."""
    from vision_runner import build_text_prompt

    model_status = runtime.assets.get(runtime.settings.model)
    if not runtime.text_ready or model_status is None or not model_status.ok:
        return False
    runtime.engine.set_default(build_text_prompt(list(_default_classes()), runtime.settings.model))
    return True


def _backend_running() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", 8000), timeout=0.2):
            return True
    except OSError:
        return False


def say(message: str) -> None:
    """Console output for the operator (the prototype banner and lifecycle lines)."""
    sys.stdout.write(message + "\n")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> None:
    global RUNTIME
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = parse_args(argv)
    say("=" * len(PROTOTYPE_LABEL))
    say(PROTOTYPE_LABEL)
    say("=" * len(PROTOTYPE_LABEL))
    assets = check_assets(settings.assets_dir)
    for status in assets.values():
        say(f"  asset {status.name:<22} {'OK (size + SHA-256)' if status.ok else 'UNAVAILABLE: ' + str(status.error)}")
    say(f"  YOLO_OFFLINE={os.environ['YOLO_OFFLINE']} YOLO_AUTOINSTALL={os.environ['YOLO_AUTOINSTALL']}")
    if not assets[settings.model].ok:
        say(f"WARNING: default model {settings.model} failed validation; Tab 1 detection is unavailable.")
    if not all(assets[name].ok for name in TEXT_ASSETS):
        say("NOTE: the text encoder files are missing or invalid; only teach-by-example (named boxes) works.")
    if not assets[HAND_LANDMARKER].ok:
        say("WARNING: hand_landmarker.task failed validation; Tab 2 gesture signals are unavailable.")
    if _backend_running():
        say("WARNING: something listens on 127.0.0.1:8000 (the real backend?). It may hold the webcam or HC-05; stop it.")
    try:
        server = PrototypeServer((DEFAULT_HOST, settings.port), PrototypeHandler)
    except OSError as exc:
        raise SystemExit(f"Cannot listen on {DEFAULT_HOST}:{settings.port} ({exc}). Stop the other server "
                         "or pass --port <free port>.") from exc
    RUNTIME = build_runtime(settings, assets)
    RUNTIME.start()
    RUNTIME.engine.preload_async()  # import torch + Ultralytics offline in the background

    def request_shutdown(signum: int, _frame: object) -> None:
        say(f"Signal {signum}: shutting down...")
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, request_shutdown)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, request_shutdown)

    RUNTIME.activate(settings.default_tab)
    say(f"Server: http://{DEFAULT_HOST}:{settings.port}/   (Ctrl+C to stop)")
    say(f"Tab 1 camera: {settings.camera_url}   Tab 2 webcam: {settings.webcam_path or 'auto (integrated)'}")
    car_mode = "disabled (--no-car)" if settings.no_car else f"auto-connect {settings.ble_address or settings.ble_name}"
    say(f"Tab 1 car BLE: {car_mode}")
    say(f"Active tab: {settings.default_tab}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        say("Shutting down: stopping the active camera and inference loop...")
        RUNTIME.shutdown()
        server.server_close()
        say("Stopped.")


if __name__ == "__main__":
    main()
