"""Loopback HTTP/MJPEG integration tests for ESP32-CAM endpoint and Esp32HttpCameraLink validation."""

from __future__ import annotations

import json
import statistics
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO

import pytest
from PIL import Image

from firmware.esp32_cam_deploy.diagnostics import DiagnosticLogger
from firmware.esp32_cam_deploy.validator import EXPECTED_VGA_SIZE, MAX_JPEG_BYTES, validate_camera_endpoints

_DEFAULT_BOOT_ID = "0123456789abcdef0123456789abcdef"
_ALT_BOOT_ID = "fedcba9876543210fedcba9876543210"
_DEFAULT_INDEX_HTML = (
    "<html><body>"
    "<code>:81/stream</code><a href='/capture'>/capture</a>"
    "<ul>"
    "<li>Sensor PID: <code>0x0026</code></li>"
    "<li>Resolution: <code>640x480</code></li>"
    "<li>JPEG quality: <code>14</code></li>"
    "<li>PSRAM: <code>yes</code></li>"
    f"<li>Boot ID: <code>{_DEFAULT_BOOT_ID}</code></li>"
    "</ul>"
    "</body></html>"
)


def _jpeg_bytes(size: tuple[int, int] = (640, 480), color: str = "teal", *, quality: int = 75) -> bytes:
    with Image.new("RGB", size, color) as img, BytesIO() as buf:
        img.save(buf, format="JPEG", quality=quality)
        return buf.getvalue()


def _noisy_vga_jpeg(seed: int, *, quality: int = 85) -> bytes:
    """Create a realistic non-uniform VGA JPEG whose byte length varies with seed."""
    img = Image.new("RGB", (640, 480))
    px = img.load()
    assert px is not None
    step = 8 + (seed * 5)
    for y in range(0, 480, 8):
        for x in range(0, 640, 8):
            val = ((x * seed + y * step) % 256)
            for dy in range(8):
                for dx in range(8):
                    px[x + dx, y + dy] = (val, (val + x) % 256, (val + y) % 256)
    with BytesIO() as buf:
        img.save(buf, format="JPEG", quality=quality)
        return buf.getvalue()


def _start_servers(
    *,
    capture_body: bytes,
    capture_status: int = 200,
    stream_frames: list[bytes] | None = None,
    stream_frame: bytes | None = None,
    stream_status: int = 200,
    redirect_capture: bool = False,
    chunked_stream: bool = False,
    index_html: str = _DEFAULT_INDEX_HTML,
    frame_delay_s: float = 0.0,
    boot_id: str = _DEFAULT_BOOT_ID,
    clock_handler: Callable[[BaseHTTPRequestHandler], None] | None = None,
    capture_headers: dict[str, str] | None = None,
    part_meta: Callable[[int], dict[str, str]] | None = None,
):
    frames = stream_frames if stream_frames is not None else [stream_frame if stream_frame is not None else capture_body] * 5
    state = {"seq": 0}
    lock = threading.Lock()

    def next_meta() -> tuple[int, int]:
        with lock:
            state["seq"] += 1
            return state["seq"], int(time.perf_counter() * 1_000_000)

    class HttpHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/":
                html = index_html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return
            if self.path == "/clock":
                if clock_handler is not None:
                    clock_handler(self)
                    return
                rx_us = int(time.perf_counter() * 1_000_000)
                tx_us = rx_us
                req_tok = self.headers.get("X-LAF-Request")
                body = json.dumps({
                    "boot_id": boot_id,
                    "camera_rx_us": rx_us,
                    "camera_tx_us": tx_us,
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-LAF-Boot-Id", boot_id)
                self.send_header("X-LAF-Clock-Rx-Us", str(rx_us))
                self.send_header("X-LAF-Clock-Tx-Us", str(tx_us))
                if req_tok is not None:
                    self.send_header("X-LAF-Request", req_tok)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/capture":
                if redirect_capture:
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1/")
                    self.end_headers()
                    return
                seq, cap_us = next_meta()
                hdrs = (
                    capture_headers
                    if capture_headers is not None
                    else {
                        "X-LAF-Boot-Id": boot_id,
                        "X-LAF-Capture-Seq": str(seq),
                        "X-LAF-Capture-Us": str(cap_us),
                    }
                )
                self.send_response(capture_status)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(capture_body)))
                for k, v in hdrs.items():
                    self.send_header(k, v)
                self.end_headers()
                if capture_status == 200:
                    self.wfile.write(capture_body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    class StreamHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path != "/stream":
                self.send_response(404)
                self.end_headers()
                return
            if stream_status != 200:
                self.send_response(stream_status)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            if chunked_stream:
                self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for idx, frame_bytes in enumerate(frames):
                if part_meta is not None:
                    hdrs = part_meta(idx)
                else:
                    seq, cap_us = next_meta()
                    hdrs = {
                        "X-LAF-Boot-Id": boot_id,
                        "X-LAF-Capture-Seq": str(seq),
                        "X-LAF-Capture-Us": str(cap_us),
                    }
                extra = "".join(f"{k}: {v}\r\n" for k, v in hdrs.items())
                part_head = (
                    f"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame_bytes)}\r\n{extra}\r\n"
                ).encode("ascii")
                payload = part_head + frame_bytes + b"\r\n"
                if chunked_stream:
                    for piece in (payload[:64], payload[64:]):
                        self.wfile.write(f"{len(piece):x}\r\n".encode("ascii") + piece + b"\r\n")
                else:
                    self.wfile.write(payload)
                self.wfile.flush()
                if frame_delay_s > 0:
                    time.sleep(frame_delay_s)
            if chunked_stream:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()

        def log_message(self, format: str, *args: object) -> None:
            return

    http_srv = ThreadingHTTPServer(("127.0.0.1", 0), HttpHandler)
    stream_srv = ThreadingHTTPServer(("127.0.0.1", 0), StreamHandler)
    t1 = threading.Thread(target=http_srv.serve_forever, daemon=True)
    t2 = threading.Thread(target=stream_srv.serve_forever, daemon=True)
    t1.start()
    t2.start()
    return http_srv, stream_srv


def test_validate_camera_endpoints_passes_with_vga_jpeg_metrics_and_backend_link(tmp_path) -> None:
    logger = DiagnosticLogger(tmp_path / "logs")
    assert EXPECTED_VGA_SIZE == (640, 480)
    assert MAX_JPEG_BYTES == 120 * 1024
    stream_frames = [_noisy_vga_jpeg(seed, quality=65 + seed * 5) for seed in range(1, 6)]
    sizes = [len(f) for f in stream_frames]
    assert len(set(sizes)) > 1
    http_srv, stream_srv = _start_servers(
        capture_body=stream_frames[0],
        stream_frames=stream_frames + [stream_frames[0]],
        frame_delay_s=0.01,
    )
    try:
        res = validate_camera_endpoints(
            "127.0.0.1",
            http_port=http_srv.server_port,
            stream_port=stream_srv.server_port,
            logger=logger,
            timeout_s=4.0,
        )
        assert res.passed is True
        assert res.index_ok is True
        assert res.clock_ok is True
        assert res.clock_boot_id == _DEFAULT_BOOT_ID
        assert res.clock_rtt_min_us is not None and res.clock_rtt_min_us > 0
        assert res.clock_rtt_median_us is not None and res.clock_rtt_median_us >= res.clock_rtt_min_us
        assert res.clock_rtt_max_us is not None and res.clock_rtt_max_us >= res.clock_rtt_median_us
        assert res.capture_ok is True
        assert res.capture_dimensions == (640, 480)
        assert res.stream_ok is True
        assert res.stream_frames_verified == 5
        assert res.stream_fps is not None and res.stream_fps > 0
        assert res.stream_frame_min_bytes == min(sizes)
        assert res.stream_frame_median_bytes == float(statistics.median(sizes))
        assert res.stream_frame_max_bytes == max(sizes)
        assert res.backend_link_ok is True
        assert res.backend_capture_dimensions == (640, 480)
        assert res.errors == []
    finally:
        http_srv.shutdown()
        http_srv.server_close()
        stream_srv.shutdown()
        stream_srv.server_close()


def test_validate_camera_endpoints_supports_chunked_mjpeg_stream(tmp_path) -> None:
    logger = DiagnosticLogger(tmp_path / "logs")
    valid_jpeg = _jpeg_bytes((640, 480))
    http_srv, stream_srv = _start_servers(capture_body=valid_jpeg, chunked_stream=True)
    try:
        res = validate_camera_endpoints(
            "127.0.0.1",
            http_port=http_srv.server_port,
            stream_port=stream_srv.server_port,
            logger=logger,
            timeout_s=4.0,
        )
        assert res.passed is True
        assert res.stream_ok is True
        assert res.stream_frames_verified >= 5
        assert res.backend_link_ok is True
    finally:
        http_srv.shutdown()
        http_srv.server_close()
        stream_srv.shutdown()
        stream_srv.server_close()


def test_validate_camera_endpoints_rejects_corrupt_oversized_qvga_incomplete_index_redirect_and_500(tmp_path) -> None:
    logger = DiagnosticLogger(tmp_path / "logs")

    # 1. Corrupt JPEG
    http_srv, stream_srv = _start_servers(capture_body=b"not-a-jpeg", stream_frame=b"not-a-jpeg")
    try:
        res = validate_camera_endpoints(
            "127.0.0.1", http_port=http_srv.server_port, stream_port=stream_srv.server_port, logger=logger, timeout_s=2.0
        )
        assert res.passed is False
        assert res.capture_ok is False
        assert res.stream_ok is False
    finally:
        http_srv.shutdown()
        http_srv.server_close()
        stream_srv.shutdown()
        stream_srv.server_close()

    # 2. Oversized (> 120 KiB) JPEG
    oversized = _jpeg_bytes((640, 480)) + (b"\x00" * (120 * 1024 + 100))
    http_srv, stream_srv = _start_servers(capture_body=oversized)
    try:
        res = validate_camera_endpoints(
            "127.0.0.1", http_port=http_srv.server_port, stream_port=stream_srv.server_port, logger=logger, timeout_s=2.0
        )
        assert res.passed is False
        assert res.capture_ok is False
    finally:
        http_srv.shutdown()
        http_srv.server_close()
        stream_srv.shutdown()
        stream_srv.server_close()

    # 3. Unexpected QVGA resolution when VGA expected
    qvga = _jpeg_bytes((320, 240))
    http_srv, stream_srv = _start_servers(capture_body=qvga)
    try:
        res = validate_camera_endpoints(
            "127.0.0.1", http_port=http_srv.server_port, stream_port=stream_srv.server_port, logger=logger, timeout_s=2.0
        )
        assert res.passed is False
        assert res.capture_ok is False
        assert res.stream_ok is False
    finally:
        http_srv.shutdown()
        http_srv.server_close()
        stream_srv.shutdown()
        stream_srv.server_close()

    # 4. Status page missing required metadata (boot ID / sensor PID / quality / PSRAM)
    http_srv, stream_srv = _start_servers(
        capture_body=_jpeg_bytes((640, 480)),
        index_html="<html><body><code>:81/stream</code><a href='/capture'>/capture</a></body></html>",
    )
    try:
        res = validate_camera_endpoints(
            "127.0.0.1", http_port=http_srv.server_port, stream_port=stream_srv.server_port, logger=logger, timeout_s=2.0
        )
        assert res.passed is False
        assert res.index_ok is False
    finally:
        http_srv.shutdown()
        http_srv.server_close()
        stream_srv.shutdown()
        stream_srv.server_close()

    # 5. Redirect and HTTP 500
    http_srv, stream_srv = _start_servers(capture_body=_jpeg_bytes(), stream_status=500, redirect_capture=True)
    try:
        res = validate_camera_endpoints(
            "127.0.0.1", http_port=http_srv.server_port, stream_port=stream_srv.server_port, logger=logger, timeout_s=2.0
        )
        assert res.passed is False
        assert any("redirect" in err.lower() for err in res.errors)
        assert any("500" in err for err in res.errors)
    finally:
        http_srv.shutdown()
        http_srv.server_close()
        stream_srv.shutdown()
        stream_srv.server_close()


@pytest.mark.parametrize(
    "case",
    ["missing_clock", "bad_boot_id", "reverse_clock", "bad_request_echo", "boot_mismatch_index", "malformed_json"],
)
def test_validate_camera_endpoints_rejects_invalid_clock_responses(tmp_path, case: str) -> None:
    logger = DiagnosticLogger(tmp_path / "logs")
    vga = _jpeg_bytes((640, 480))

    def bad_clock(handler: BaseHTTPRequestHandler) -> None:
        if case == "missing_clock":
            handler.send_response(404)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        if case == "malformed_json":
            body = b"{bad"
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)
            return
        boot = {
            "bad_boot_id": _DEFAULT_BOOT_ID.upper(),
            "boot_mismatch_index": _ALT_BOOT_ID,
        }.get(case, _DEFAULT_BOOT_ID)
        rx_us = 200_000
        tx_us = 199_999 if case == "reverse_clock" else 200_100
        req_tok = "wrong" if case == "bad_request_echo" else (handler.headers.get("X-LAF-Request") or "")
        body = json.dumps({"boot_id": boot, "camera_rx_us": rx_us, "camera_tx_us": tx_us}).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("X-LAF-Boot-Id", boot)
        handler.send_header("X-LAF-Clock-Rx-Us", str(rx_us))
        handler.send_header("X-LAF-Clock-Tx-Us", str(tx_us))
        handler.send_header("X-LAF-Request", req_tok)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    http_srv, stream_srv = _start_servers(capture_body=vga, clock_handler=bad_clock)
    try:
        res = validate_camera_endpoints(
            "127.0.0.1", http_port=http_srv.server_port, stream_port=stream_srv.server_port, logger=logger, timeout_s=2.0
        )
        assert res.passed is False
        assert res.clock_ok is False
        assert any("/clock" in err for err in res.errors)
    finally:
        http_srv.shutdown()
        http_srv.server_close()
        stream_srv.shutdown()
        stream_srv.server_close()


@pytest.mark.parametrize(
    "case",
    [
        "capture_missing_headers",
        "capture_boot_mismatch",
        "capture_zero_seq",
        "stream_missing_headers",
        "stream_boot_mismatch",
        "stream_duplicate_seq",
        "stream_regressing_us",
    ],
)
def test_validate_camera_endpoints_rejects_missing_malformed_or_regressing_frame_metadata(tmp_path, case: str) -> None:
    logger = DiagnosticLogger(tmp_path / "logs")
    vga = _jpeg_bytes((640, 480))

    capture_headers: dict[str, str] | None = None
    part_meta: Callable[[int], dict[str, str]] | None = None

    if case == "capture_missing_headers":
        capture_headers = {}
    elif case == "capture_boot_mismatch":
        capture_headers = {"X-LAF-Boot-Id": _ALT_BOOT_ID, "X-LAF-Capture-Seq": "1", "X-LAF-Capture-Us": "1000"}
    elif case == "capture_zero_seq":
        capture_headers = {"X-LAF-Boot-Id": _DEFAULT_BOOT_ID, "X-LAF-Capture-Seq": "0", "X-LAF-Capture-Us": "1000"}
    elif case == "stream_missing_headers":
        def part_meta_missing(_idx: int) -> dict[str, str]:
            return {}

        part_meta = part_meta_missing
    elif case == "stream_boot_mismatch":
        def part_meta_boot(idx: int) -> dict[str, str]:
            return {
                "X-LAF-Boot-Id": _ALT_BOOT_ID if idx == 2 else _DEFAULT_BOOT_ID,
                "X-LAF-Capture-Seq": str(idx + 10),
                "X-LAF-Capture-Us": str(10_000 + idx * 1000),
            }

        part_meta = part_meta_boot
    elif case == "stream_duplicate_seq":
        def part_meta_dup(idx: int) -> dict[str, str]:
            return {
                "X-LAF-Boot-Id": _DEFAULT_BOOT_ID,
                "X-LAF-Capture-Seq": "10" if idx >= 1 else "9",
                "X-LAF-Capture-Us": str(10_000 + idx * 1000),
            }

        part_meta = part_meta_dup
    elif case == "stream_regressing_us":
        def part_meta_reg(idx: int) -> dict[str, str]:
            return {
                "X-LAF-Boot-Id": _DEFAULT_BOOT_ID,
                "X-LAF-Capture-Seq": str(idx + 10),
                "X-LAF-Capture-Us": "10000" if idx == 0 else "9999",
            }

        part_meta = part_meta_reg

    http_srv, stream_srv = _start_servers(
        capture_body=vga,
        capture_headers=capture_headers,
        part_meta=part_meta,
    )
    try:
        res = validate_camera_endpoints(
            "127.0.0.1", http_port=http_srv.server_port, stream_port=stream_srv.server_port, logger=logger, timeout_s=2.0
        )
        assert res.passed is False
        if case.startswith("capture_"):
            assert res.capture_ok is False
        else:
            assert res.stream_ok is False
    finally:
        http_srv.shutdown()
        http_srv.server_close()
        stream_srv.shutdown()
        stream_srv.server_close()
