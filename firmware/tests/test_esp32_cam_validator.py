"""Loopback HTTP/MJPEG integration tests for ESP32-CAM endpoint and Esp32HttpCameraLink validation."""

from __future__ import annotations

import statistics
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO

from PIL import Image

from firmware.esp32_cam_deploy.diagnostics import DiagnosticLogger
from firmware.esp32_cam_deploy.validator import EXPECTED_VGA_SIZE, MAX_JPEG_BYTES, validate_camera_endpoints

_DEFAULT_INDEX_HTML = (
    "<html><body>"
    "<code>:81/stream</code><a href='/capture'>/capture</a>"
    "<ul>"
    "<li>Sensor PID: <code>0x0026</code></li>"
    "<li>Resolution: <code>640x480</code></li>"
    "<li>JPEG quality: <code>14</code></li>"
    "<li>PSRAM: <code>yes</code></li>"
    "<li>Boot ID: <code>0123456789abcdef0123456789abcdef</code></li>"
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
):
    frames = stream_frames if stream_frames is not None else [stream_frame if stream_frame is not None else capture_body] * 5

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
            if self.path == "/capture":
                if redirect_capture:
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1/")
                    self.end_headers()
                    return
                self.send_response(capture_status)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(capture_body)))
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
            for frame_bytes in frames:
                part_head = (
                    b"--frame\r\nContent-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(frame_bytes)}\r\n\r\n".encode("ascii")
                )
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
