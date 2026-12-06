"""HTTP layer tests: Origin/Host checks, keep-alive safety, idle streams, port conflicts, routing.

These import ``server`` (which imports torch/ultralytics) but load no model and need no GPU.
"""

import http.client
import json
import socket
import threading
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("torch")
pytest.importorskip("ultralytics")
import server  # noqa: E402


class StubRuntime:
    def __init__(self):
        self.stopping = threading.Event()
        self.settings = SimpleNamespace(model="yoloe-26s-seg.pt", camera_url="http://127.0.0.1:8081/stream")
        self.controller = SimpleNamespace(stop=lambda: None, label="target", evidence=lambda: None)
        self.camera = SimpleNamespace(latest=lambda: None, configure=lambda url: url)
        self.driver = SimpleNamespace(preview=lambda: None)
        self.actions: list[str] = []

    def state(self):
        return {"ok": True}

    def action(self, name):
        self.actions.append(name)
        return (409, {"error": "not valid"}) if name == "search/start" else (200, {"ok": True})


@pytest.fixture
def live():
    stub = StubRuntime()
    previous, server.RUNTIME = server.RUNTIME, stub
    httpd = server.PrototypeServer(("127.0.0.1", 0), server.PrototypeHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1], stub
    finally:
        stub.stopping.set()
        httpd.shutdown()
        httpd.server_close()
        server.RUNTIME = previous


def request_threads() -> int:
    return sum("process_request_thread" in t.name for t in threading.enumerate())


def test_unknown_post_with_a_body_does_not_desync_the_kept_alive_connection(live):
    port, _ = live
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("POST", "/api/nope", body=json.dumps({"a": 1}), headers={"Content-Type": "application/json"})
    first = conn.getresponse()
    first.read()
    assert first.status == 404
    conn.request("GET", "/api/state")  # same connection: must not read the old body as a request
    second = conn.getresponse()
    assert second.status == 200 and json.loads(second.read()) == {"ok": True}
    conn.close()


def test_forbidden_origin_is_rejected_and_the_connection_is_closed(live):
    port, stub = live
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("POST", "/api/estop", body="{}", headers={"Origin": "http://evil.example"})
    response = conn.getresponse()
    response.read()
    assert response.status == 403
    assert response.getheader("Connection") == "close"
    assert stub.actions == []  # the action never ran
    conn.close()


def test_foreign_host_header_is_rejected(live):
    port, _ = live
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.putrequest("GET", "/api/state", skip_host=True)
    conn.putheader("Host", "attacker.example")
    conn.endheaders()
    response = conn.getresponse()
    response.read()
    assert response.status == 403
    conn.close()


def test_oversized_body_is_refused_and_the_connection_is_closed(live):
    port, _ = live
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.putrequest("POST", "/api/prompt")
    conn.putheader("Content-Type", "application/json")
    conn.putheader("Content-Length", str(server.MAX_JSON_BYTES + 1))
    conn.endheaders()
    response = conn.getresponse()
    response.read()
    assert response.status == 400
    assert response.getheader("Connection") == "close"
    conn.close()


def test_actions_are_routed_and_errors_are_passed_through(live):
    port, stub = live
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("POST", "/api/estop", body="")
    ok = conn.getresponse()
    ok.read()
    assert ok.status == 200
    conn.request("POST", "/api/search/start", body="{}")
    refused = conn.getresponse()
    refused.read()
    assert refused.status == 409
    assert stub.actions == ["estop", "search/start"]
    conn.close()


def test_idle_stream_handler_exits_after_the_browser_disconnects(live, monkeypatch):
    port, _ = live
    monkeypatch.setattr(server, "STREAM_KEEPALIVE_SECONDS", 0.1)
    baseline = request_threads()
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.sendall(f"GET /api/robot.mjpg HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
    assert b"multipart/x-mixed-replace" in sock.recv(4096)  # headers arrive; no frames ever follow
    assert request_threads() == baseline + 1
    sock.close()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and request_threads() > baseline:
        time.sleep(0.05)
    assert request_threads() == baseline  # the idle poller noticed the closed socket and left


def test_a_busy_port_fails_loudly_instead_of_being_shared():
    holder = socket.socket()
    holder.bind(("127.0.0.1", 0))
    holder.listen()
    port = holder.getsockname()[1]
    try:
        with pytest.raises(OSError):
            server.PrototypeServer(("127.0.0.1", port), server.PrototypeHandler)
    finally:
        holder.close()
