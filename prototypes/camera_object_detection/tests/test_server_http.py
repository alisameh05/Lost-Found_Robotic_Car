"""HTTP + tab-lifecycle tests with in-test fakes (no ESP32-CAM, webcam, GPU or model files)."""

import base64
import http.client
import io
import json
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import server
from local_assets import ASSETS, AssetStatus
from PIL import Image


class FakeCamera:
    def __init__(self, calls):
        self.calls = calls
        self.url = "http://192.168.1.152:81/stream"
        self.frame = None

    def start(self):
        self.calls.append("camera.start")

    def stop(self):
        self.calls.append("camera.stop")

    def configure(self, url):
        if "8.8.8.8" in url:
            raise ValueError("Refusing non-LAN IP address")
        self.url = url
        return url

    def latest(self):
        return self.frame

    def is_fresh(self, max_age=2.0):
        return self.frame is not None

    def status(self):
        return {"url": self.url, "connected": self.frame is not None, "fps": 0.0, "frames": 0, "error": None}


class FakeRunner:
    def __init__(self, calls):
        self.calls = calls
        self.conf = 0.25
        self.specs = []

    def start(self):
        self.calls.append("runner.start")

    def stop(self):
        self.calls.append("runner.stop")

    def set_conf(self, value):
        self.conf = max(0.05, min(0.95, float(value)))
        return self.conf

    def set_prompt(self, spec):
        self.specs.append(spec)
        return {"model": spec.model, "device": "cpu", "label": spec.label, "classes": list(spec.class_names),
                "boxes": len(spec.boxes), "warmup_ms": 1.0}

    def clear(self):
        self.calls.append("runner.clear")

    def status(self):
        return {"state": "idle", "conf": self.conf, "inference_fps": 0.0, "frames_scanned": 0, "last": None, "error": None}


class FakeGestures:
    def __init__(self, calls):
        self.calls = calls
        self.events = []
        self.cond = threading.Condition()

    def start(self):
        self.calls.append("gestures.start")

    def stop(self):
        self.calls.append("gestures.stop")

    def preview(self):
        return None

    def status(self):
        return {"running": False, "signal": 0, "name": "STOP", "label": "Idle", "capture_fps": 0.0}

    def emit(self, signal):
        with self.cond:
            event_id = len(self.events) + 1
            payload = {"id": event_id, "signal": signal, "name": "x", "label": "y", "time": "t"}
            event = SimpleNamespace(id=event_id, as_dict=lambda p=payload: p)
            self.events.append(event)
            self.cond.notify_all()

    def wait_events(self, after, timeout):
        with self.cond:
            self.cond.wait_for(lambda: len(self.events) > after, timeout=timeout)
            return [e for e in self.events if e.id > after]

    def clear_events(self):
        self.calls.append("gestures.clear_events")
        return len(self.events)


class FakeEngine:
    def __init__(self):
        self.default = None

    def set_default(self, spec):
        self.default = spec

    def status(self):
        return {"runtime": "ready", "device": "cpu", "target": None}


def make_runtime(capture=None):
    calls = []
    settings = server.Settings(camera_url="http://192.168.1.152", port=0, webcam_path=None,
                               default_tab="vision", assets_dir=Path("."), model="yoloe-26s-seg.pt")
    assets = {name: AssetStatus(name, True, None) for name in ASSETS}
    assets["yoloe-26n-seg.pt"] = AssetStatus("yoloe-26n-seg.pt", False, "missing")
    rt = server.Runtime(settings, camera=FakeCamera(calls), engine=FakeEngine(), runner=FakeRunner(calls),
                        gestures=FakeGestures(calls), assets=assets,
                        capture=capture or (lambda url: b"\xff\xd8capture\xff\xd9"))
    return rt, calls


@pytest.fixture
def live():
    rt, calls = make_runtime()
    previous, server.RUNTIME = server.RUNTIME, rt
    httpd = server.PrototypeServer(("127.0.0.1", 0), server.PrototypeHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1], rt, calls
    finally:
        rt.stopping.set()
        httpd.shutdown()
        httpd.server_close()
        server.RUNTIME = previous


def call(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    payload = json.dumps(body) if body is not None else None
    conn.request(method, path, body=payload, headers=headers or {})
    response = conn.getresponse()
    data = response.read()
    conn.close()
    return response, data


def png_data_url(w=64, h=48):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (200, 30, 30)).save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


# --- tab lifecycle -------------------------------------------------------------------------------


def test_switching_tabs_stops_the_inactive_hardware_before_starting_the_other():
    rt, calls = make_runtime()
    rt.activate("vision")
    assert calls == ["camera.start", "runner.start"]
    calls.clear()
    result = rt.activate("gestures")
    assert calls == ["runner.stop", "camera.stop", "gestures.start"]
    assert result == {"active_tab": "gestures", "changed": True, "stopped": "vision", "stop_ms": result["stop_ms"]}
    calls.clear()
    rt.activate("vision")
    assert calls == ["gestures.stop", "camera.start", "runner.start"]
    calls.clear()
    assert rt.activate("vision")["changed"] is False
    assert calls == []
    with pytest.raises(ValueError):
        rt.activate("both")


def test_shutdown_stops_the_active_tab_and_refuses_new_switches():
    rt, calls = make_runtime()
    rt.activate("gestures")
    calls.clear()
    rt.shutdown()
    assert calls == ["gestures.stop"] and rt.active_tab is None
    with pytest.raises(RuntimeError):
        rt.activate("vision")


def test_concurrent_switch_requests_never_run_both_tabs():
    rt, calls = make_runtime()
    threads = [threading.Thread(target=rt.activate, args=(tab,)) for tab in ["vision", "gestures"] * 10]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    running = set()
    for c in calls:
        name, action = c.split(".")
        if action == "start":
            running.add("vision" if name in ("camera", "runner") else "gestures")
        elif action == "stop":
            running.discard("vision" if name in ("camera", "runner") else "gestures")
        assert len(running) <= 1, calls


def test_snapshot_prefers_the_live_stream_frame_and_falls_back_to_capture():
    captured = []
    rt, _ = make_runtime(capture=lambda url: captured.append(url) or b"\xff\xd8cap\xff\xd9")
    with pytest.raises(PermissionError):
        rt.snapshot()
    rt.activate("vision")
    assert rt.snapshot() == (b"\xff\xd8cap\xff\xd9", "capture")
    assert captured == ["http://192.168.1.152:81/stream"]
    rt.camera.frame = SimpleNamespace(jpeg=b"\xff\xd8live\xff\xd9", seq=3)
    assert rt.snapshot() == (b"\xff\xd8live\xff\xd9", "stream")


def test_snapshot_falls_back_to_an_older_stream_frame_when_capture_fails():
    def failing(url):
        raise OSError("timed out")

    rt, _ = make_runtime(capture=failing)
    rt.activate("vision")
    with pytest.raises(OSError):
        rt.snapshot()  # nothing at all to return
    rt.camera.frame = SimpleNamespace(jpeg=b"\xff\xd8old\xff\xd9", seq=9)
    rt.camera.is_fresh = lambda max_age=2.0: False
    assert rt.snapshot() == (b"\xff\xd8old\xff\xd9", "stream")


def test_fetch_capture_validates_the_lan_url_and_jpeg(monkeypatch):
    monkeypatch.setattr("lan.socket.getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("192.168.1.152", 80))])
    seen = []

    class Resp:
        status = 200

        def __init__(self, data):
            self.data = data

        def read(self, n):
            return self.data[:n]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def opener(data):
        def open_(req, timeout):
            seen.append((req.full_url, timeout))
            return Resp(data)
        return open_

    assert server.fetch_capture("http://192.168.1.152:81/stream", opener=opener(b"\xff\xd8x")) == b"\xff\xd8x"
    assert seen[0][0] == "http://192.168.1.152/capture"
    with pytest.raises(RuntimeError):
        server.fetch_capture("http://192.168.1.152", opener=opener(b"<html>"))
    monkeypatch.setattr("lan.socket.getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("8.8.8.8", 80))])
    with pytest.raises(ValueError):
        server.fetch_capture("http://camera.example", opener=opener(b"\xff\xd8x"))


# --- HTTP layer ----------------------------------------------------------------------------------


def test_status_reports_tab_assets_models_and_offline_flags(live):
    port, rt, _ = live
    rt.activate("vision")
    response, data = call(port, "GET", "/api/status")
    status = json.loads(data)
    assert response.status == 200
    assert status["prototype"].startswith("PROTOTYPE — unqualified Fixture")
    assert status["active_tab"] == "vision"
    assert status["models"] == ["yoloe-26s-seg.pt"]  # the nano model failed validation in this fake
    assert status["offline"] == {"YOLO_OFFLINE": "true", "YOLO_AUTOINSTALL": "false"}
    assert status["vision"]["capture_url"] == "http://192.168.1.152/capture"


def test_index_page_shows_the_prototype_banner_and_tab1_car_controls(live):
    port, _, _ = live
    response, data = call(port, "GET", "/")
    assert response.status == 200
    html = data.decode("utf-8")
    assert "PROTOTYPE — unqualified Fixture" in html
    for marker in (
        'id="pillCar"',
        'id="carCard"',
        "Advisory only — never stops motors",
        "/api/car/command",
        "/api/car/stop",
        "navigator.sendBeacon",
    ):
        assert marker in html


def test_post_tab_switches_and_rejects_unknown_tabs(live):
    port, rt, calls = live
    response, data = call(port, "POST", "/api/tab", {"tab": "gestures"})
    assert response.status == 200 and json.loads(data)["active_tab"] == "gestures"
    assert rt.active_tab == "gestures" and calls == ["gestures.start"]
    response, _ = call(port, "POST", "/api/tab", {"tab": "car"})
    assert response.status == 400


def test_target_requires_tab_one_and_validates_input(live):
    port, rt, _ = live
    body = {"image_base64": png_data_url(), "roi": [8, 8, 30, 30], "model": "yoloe-26s-seg.pt", "label": "keys", "conf": 0.4}
    response, data = call(port, "POST", "/api/vision/target", body)
    assert response.status == 409 and "Tab 1" in json.loads(data)["error"]
    rt.activate("vision")
    response, data = call(port, "POST", "/api/vision/target", body)
    assert response.status == 200, data
    spec = rt.runner.specs[-1]
    # Legacy single roi/label body: one class.
    assert spec.class_names == ("keys",) and spec.boxes == ((8.0, 8.0, 38.0, 38.0),) and spec.ref_size == (64, 48)
    assert rt.runner.conf == 0.4
    response, _ = call(port, "POST", "/api/vision/target", {**body, "model": "yoloe-26n-seg.pt"})
    assert response.status == 400  # failed validation: not selectable
    response, _ = call(port, "POST", "/api/vision/target", {**body, "model": "yolov8s-world.pt"})
    assert response.status == 400
    response, _ = call(port, "POST", "/api/vision/target", {**body, "roi": [0, 0, 1, 1]})
    assert response.status == 400
    response, _ = call(port, "POST", "/api/vision/target", {**body, "image_base64": "data:image/png;base64,!!!"})
    assert response.status == 400


def test_target_accepts_several_named_boxes(live):
    port, rt, _ = live
    rt.activate("vision")
    body = {"image_base64": png_data_url(), "model": "yoloe-26s-seg.pt",
            "boxes": [{"roi": [2, 2, 20, 20], "label": "keys"}, {"roi": [30, 10, 20, 20], "label": "phone"},
                      {"roi": [10, 25, 15, 15], "label": "KEYS"}]}
    response, data = call(port, "POST", "/api/vision/target", body)
    assert response.status == 200, data
    reply = json.loads(data)
    assert reply["classes"] == ["keys", "phone"] and reply["boxes"] == 3
    spec = rt.runner.specs[-1]
    assert spec.class_ids == (0, 1, 0) and spec.boxes[1] == (30.0, 10.0, 50.0, 30.0)
    for bad in ([], "keys", [{"roi": [2, 2, 20, 20], "label": ""}], [{"roi": [2, 2, 20, 20]}], ["box"],
                [{"roi": [0, 0, 1, 1], "label": "keys"}]):
        response, data = call(port, "POST", "/api/vision/target", {**body, "boxes": bad})
        assert response.status == 400, (bad, data)


def test_settings_clear_camera_and_event_clear_routes(live):
    port, rt, calls = live
    response, data = call(port, "POST", "/api/vision/settings", {"conf": 0.6})
    assert response.status == 200 and json.loads(data)["conf"] == 0.6
    response, _ = call(port, "POST", "/api/vision/settings", {"conf": "abc"})
    assert response.status == 400
    response, _ = call(port, "POST", "/api/vision/target/clear")
    assert response.status == 200 and "runner.clear" in calls
    response, _ = call(port, "POST", "/api/vision/camera", {"base_url": "http://8.8.8.8"})
    assert response.status == 400
    response, _ = call(port, "POST", "/api/gestures/events/clear")
    assert response.status == 200 and "gestures.clear_events" in calls


def test_snapshot_route(live):
    port, rt, _ = live
    response, _ = call(port, "GET", "/api/vision/snapshot")
    assert response.status == 409
    rt.activate("vision")
    response, data = call(port, "GET", "/api/vision/snapshot")
    assert response.status == 200 and data.startswith(b"\xff\xd8")
    assert response.getheader("X-Snapshot-Source") == "capture"


def test_sse_streams_signal_events(live):
    port, rt, _ = live
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.sendall(f"GET /api/gestures/events HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
    buf = b""
    while b"event: hello" not in buf:
        buf += sock.recv(4096)
    assert b"text/event-stream" in buf
    rt.gestures.emit(2)
    deadline = time.monotonic() + 5
    while b"event: signal" not in buf and time.monotonic() < deadline:
        buf += sock.recv(4096)
    assert b'"signal": 2' in buf and b"id: 1" in buf
    sock.close()


def test_forbidden_origin_and_host_are_rejected(live):
    port, rt, calls = live
    response, _ = call(port, "POST", "/api/tab", {"tab": "vision"}, headers={"Origin": "http://evil.example"})
    assert response.status == 403 and response.getheader("Connection") == "close"
    assert calls == []
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.putrequest("GET", "/api/status", skip_host=True)
    conn.putheader("Host", "attacker.example")
    conn.endheaders()
    response = conn.getresponse()
    response.read()
    assert response.status == 403
    conn.close()


def test_unknown_post_with_a_body_does_not_desync_keep_alive(live):
    port, _, _ = live
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("POST", "/api/nope", body=json.dumps({"a": 1}), headers={"Content-Type": "application/json"})
    first = conn.getresponse()
    first.read()
    assert first.status == 404
    conn.request("GET", "/api/status")
    second = conn.getresponse()
    assert second.status == 200 and "active_tab" in json.loads(second.read())
    conn.close()


def test_oversized_body_is_refused_and_the_connection_closed(live):
    port, _, _ = live
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.putrequest("POST", "/api/vision/target")
    conn.putheader("Content-Length", str(server.MAX_JSON_BYTES + 1))
    conn.endheaders()
    response = conn.getresponse()
    response.read()
    assert response.status == 400 and response.getheader("Connection") == "close"
    conn.close()


def request_threads():
    return sum("process_request_thread" in t.name for t in threading.enumerate())


@pytest.mark.parametrize("path", ["/stream/robot", "/stream/webcam"])
def test_idle_stream_handler_exits_after_the_browser_disconnects(live, monkeypatch, path):
    port, _, _ = live
    monkeypatch.setattr(server, "STREAM_KEEPALIVE_SECONDS", 0.1)
    baseline = request_threads()
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
    assert b"multipart/x-mixed-replace" in sock.recv(4096)
    sock.close()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and request_threads() > baseline:
        time.sleep(0.05)
    assert request_threads() == baseline


def test_stream_starts_with_a_valid_placeholder_part_before_the_first_frame(live):
    port, rt, _ = live
    rt.activate("gestures")  # no preview yet
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.sendall(f"GET /stream/webcam HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
    buf = b""
    deadline = time.monotonic() + 5
    while b"\xff\xd9\r\n" not in buf and time.monotonic() < deadline:
        buf += sock.recv(65536)
    sock.close()
    body = buf.split(b"\r\n\r\n", 1)[1]
    assert body.startswith(b"--frame\r\nContent-Type: image/jpeg\r\n")
    assert server.placeholder_jpeg() in body


def test_robot_stream_serves_frames_only_while_tab_one_is_active(live):
    port, rt, _ = live
    rt.activate("vision")
    rt.camera.frame = SimpleNamespace(jpeg=b"\xff\xd8abc\xff\xd9", seq=1)
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.sendall(f"GET /stream/robot HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
    buf = b""
    deadline = time.monotonic() + 5
    while b"\xff\xd8abc\xff\xd9" not in buf and time.monotonic() < deadline:
        buf += sock.recv(4096)
    assert b"Content-Type: image/jpeg" in buf
    sock.close()


def test_a_busy_port_fails_loudly():
    holder = socket.socket()
    holder.bind(("127.0.0.1", 0))
    holder.listen()
    try:
        with pytest.raises(OSError):
            server.PrototypeServer(("127.0.0.1", holder.getsockname()[1]), server.PrototypeHandler)
    finally:
        holder.close()


def test_no_simulation_or_backend_command_link_remains():
    here = Path(server.__file__).resolve().parent
    assert not (here / "gesture_drive.py").exists() and not (here / "target_search.py").exists()
    source = "\n".join(p.read_text(encoding="utf-8") for p in here.glob("*.py"))
    for forbidden in ("--sim-car", "SimulatedLink", "serial_link", "BleTerminalCommandLink"):
        assert forbidden not in source


def test_target_by_class_names(live):
    port, rt, _ = live
    rt.activate("vision")
    body = {"mode": "text", "classes": ["cup", "Keys", "cell phone", "keys", " "], "model": "yoloe-26s-seg.pt", "conf": 0.3}
    response, data = call(port, "POST", "/api/vision/target", body)
    assert response.status == 200, data
    spec = rt.runner.specs[-1]
    assert spec.mode == "text" and spec.class_names == ("cup", "Keys", "cell phone") and spec.boxes == ()
    assert rt.runner.conf == 0.3
    response, data = call(port, "POST", "/api/vision/target", {"classes": "bottle, wallet"})
    assert response.status == 200 and rt.runner.specs[-1].class_names == ("bottle", "wallet")
    for bad in ([], "", [" "], ["<script>"], 5):
        response, data = call(port, "POST", "/api/vision/target", {"mode": "text", "classes": bad})
        assert response.status == 400, (bad, data)


def test_class_names_need_the_text_encoder_assets(live):
    port, rt, _ = live
    rt.activate("vision")
    rt.assets["mobileclip2_b.ts"] = AssetStatus("mobileclip2_b.ts", False, "missing")
    assert json.loads(call(port, "GET", "/api/status")[1])["text_ready"] is False
    response, data = call(port, "POST", "/api/vision/target", {"mode": "text", "classes": ["cup"]})
    assert response.status == 400 and "text encoder" in json.loads(data)["error"]
    assert server.install_default_classes(rt) is False and rt.engine.default is None


def test_default_classes_are_installed_and_reported(live):
    port, rt, _ = live
    assert server.install_default_classes(rt) is True
    spec = rt.engine.default
    assert spec.mode == "text" and spec.model == "yoloe-26s-seg.pt"
    assert {"person", "cup", "cell phone", "keys", "wallet"} <= set(spec.class_names)
    status = json.loads(call(port, "GET", "/api/status")[1])
    assert status["text_ready"] is True and status["default_classes"] == list(spec.class_names)


# --- car BLE control & lifecycle -----------------------------------------------------------------


class FakeCarTransport:
    def __init__(self) -> None:
        self.address = "11:22:33:44:55:66"
        self.writes: list[bytes] = []
        self.alive = True
        self._wake = threading.Event()

    def wake(self) -> None:
        self._wake.set()

    def poll(self) -> bool:
        return self.alive

    def wait(self, timeout: float) -> bool:
        self._wake.wait(timeout)
        self._wake.clear()
        return self.alive

    def read(self) -> bytes:
        return b""

    def write(self, data: bytes) -> None:
        self.writes.append(data)


@pytest.fixture
def live_with_car():
    from contextlib import contextmanager

    from car_link import CarLink

    transports: list[FakeCarTransport] = []

    @contextmanager
    def opener():
        t = FakeCarTransport()
        transports.append(t)
        yield t

    calls = []
    settings = server.Settings(camera_url="http://192.168.1.152", port=0, webcam_path=None,
                               default_tab="vision", assets_dir=Path("."), model="yoloe-26s-seg.pt")
    assets = {name: AssetStatus(name, True, None) for name in ASSETS}
    car = CarLink(enabled=True, open_transport=opener, ble_name="HC-05", reconnect_delay=0.02, max_reconnect_delay=0.04)
    rt = server.Runtime(settings, camera=FakeCamera(calls), engine=FakeEngine(), runner=FakeRunner(calls),
                        gestures=FakeGestures(calls), assets=assets, car=car)
    rt.start()
    deadline = time.monotonic() + 2.0
    while not rt.car.status()["connected"] and time.monotonic() < deadline:
        time.sleep(0.01)
    assert rt.car.status()["connected"] is True

    previous, server.RUNTIME = server.RUNTIME, rt
    httpd = server.PrototypeServer(("127.0.0.1", 0), server.PrototypeHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1], rt, transports
    finally:
        rt.shutdown()
        httpd.shutdown()
        httpd.server_close()
        server.RUNTIME = previous


def test_parse_args_accepts_car_options(monkeypatch):
    monkeypatch.setenv("LAF_BLE_TERMINAL_ADDRESS", "AA:BB:CC:DD:EE:FF")
    monkeypatch.setenv("LAF_BLE_TERMINAL_NAME", "MyCar")
    s1 = server.parse_args([])
    assert s1.ble_address == "AA:BB:CC:DD:EE:FF"
    assert s1.ble_name == "MyCar"
    assert s1.no_car is False

    s2 = server.parse_args(["--ble-address", "00:11:22:33:44:55", "--ble-name", "HC05", "--no-car"])
    assert s2.ble_address == "00:11:22:33:44:55"
    assert s2.ble_name == "HC05"
    assert s2.no_car is True


def test_status_exposes_car_and_tab_switch_stops_car(live_with_car):
    port, rt, transports = live_with_car
    rt.activate("vision")
    resp, data = call(port, "GET", "/api/status")
    assert resp.status == 200
    status = json.loads(data)
    assert status["car"]["connected"] is True
    assert status["car"]["device_name"] == "HC-05"

    resp, _ = call(port, "POST", "/api/car/command", {"direction": "forward"})
    assert resp.status == 200
    assert transports[-1].writes[-1] == b"W"

    # Switching from Tab 1 to Tab 2 must stop the car immediately.
    resp, _ = call(port, "POST", "/api/tab", {"tab": "gestures"})
    assert resp.status == 200
    assert transports[-1].writes[-1] == b"X"
    assert rt.car.status()["output"] is None


def test_car_command_stop_connect_and_disconnect_routes(live_with_car):
    port, rt, transports = live_with_car

    # Off Tab 1: drive fails with 409, stop still succeeds with 200.
    resp, _ = call(port, "POST", "/api/car/command", {"direction": "forward"})
    assert resp.status == 409
    resp, _ = call(port, "POST", "/api/car/command", {"direction": "stop"})
    assert resp.status == 200

    # On Tab 1: all four directions work and invalid direction returns 400.
    rt.activate("vision")
    for direction, expected in (("forward", b"W"), ("backward", b"S"), ("left", b"A"), ("right", b"D")):
        resp, _ = call(port, "POST", "/api/car/command", {"direction": direction})
        assert resp.status == 200
        assert transports[-1].writes[-1] == expected
    resp, _ = call(port, "POST", "/api/car/command", {"direction": "spin"})
    assert resp.status == 400

    # Unconditional /api/car/stop works (even with empty {} like sendBeacon).
    resp, data = call(port, "POST", "/api/car/stop", {})
    assert resp.status == 200
    assert json.loads(data)["car"]["output"] is None
    assert transports[-1].writes[-1] == b"X"

    # Cross-origin blocked.
    resp, _ = call(port, "POST", "/api/car/stop", {}, headers={"Origin": "http://evil.example"})
    assert resp.status == 403

    # Disconnect sends X and subsequent drive returns 503.
    resp, data = call(port, "POST", "/api/car/disconnect", {})
    assert resp.status == 200
    assert json.loads(data)["car"]["state"] == "disconnected"
    resp, _ = call(port, "POST", "/api/car/command", {"direction": "forward"})
    assert resp.status == 503
    resp, _ = call(port, "POST", "/api/car/stop", {"reason": "PageHide"})
    assert resp.status == 200

    # Reconnect works.
    resp, _ = call(port, "POST", "/api/car/connect", {})
    assert resp.status == 200
    deadline = time.monotonic() + 2.0
    while not rt.car.status()["connected"] and time.monotonic() < deadline:
        time.sleep(0.01)
    assert rt.car.status()["connected"] is True


def test_car_connect_returns_409_and_drive_returns_503_when_disabled(live):
    port, rt, _ = live
    rt.activate("vision")
    resp, _ = call(port, "POST", "/api/car/connect", {})
    assert resp.status == 409
    resp, _ = call(port, "POST", "/api/car/command", {"direction": "forward"})
    assert resp.status == 503
    resp, _ = call(port, "POST", "/api/car/stop", {})
    assert resp.status == 200

