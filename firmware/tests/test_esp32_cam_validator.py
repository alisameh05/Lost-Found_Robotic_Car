"""Loopback HTTP/MJPEG integration tests for ESP32-CAM endpoint and Esp32HttpCameraLink validation."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO

from PIL import Image

from firmware.esp32_cam_deploy.diagnostics import DiagnosticLogger
from firmware.esp32_cam_deploy.validator import validate_camera_endpoints


def _jpeg_bytes(size: tuple[int, int] = (320, 240), color: str = "teal") -> bytes:
    with Image.new("RGB", size, color) as img, BytesIO() as buf:
        img.save(buf, format="JPEG")
        return buf.getvalue()


def _start_servers(
    *,
    capture_body: bytes,
    capture_status: int = 200,
    stream_frame: bytes | None = None,
    stream_status: int = 200,
    redirect_capture: bool = False,
    chunked_stream: bool = False,
):
    frame_bytes = stream_frame if stream_frame is not None else capture_body

    class HttpHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/":
                html = b"<html><body><code>:81/stream</code><a href='/capture'>/capture</a></body></html>"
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
            part_head = (
                b"--frame\r\nContent-Type: image/jpeg\r\n"
                + f"Content-Length: {len(frame_bytes)}\r\n\r\n".encode("ascii")
            )
            for _ in range(3):
                payload = part_head + frame_bytes + b"\r\n"
                if chunked_stream:
                    for piece in (payload[:64], payload[64:]):
                        self.wfile.write(f"{len(piece):x}\r\n".encode("ascii") + piece + b"\r\n")
                else:
                    self.wfile.write(payload)
                self.wfile.flush()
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


def test_validate_camera_endpoints_passes_with_valid_jpeg_and_backend_link(tmp_path) -> None:
    logger = DiagnosticLogger(tmp_path / "logs")
    valid_jpeg = _jpeg_bytes((320, 240))
    http_srv, stream_srv = _start_servers(capture_body=valid_jpeg)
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
        assert res.capture_dimensions == (320, 240)
        assert res.stream_ok is True
        assert res.stream_frames_verified >= 2
        assert res.backend_link_ok is True
        assert res.backend_capture_dimensions == (320, 240)
        assert res.errors == []
    finally:
        http_srv.shutdown()
        http_srv.server_close()
        stream_srv.shutdown()
        stream_srv.server_close()


def test_validate_camera_endpoints_supports_chunked_mjpeg_stream(tmp_path) -> None:
    logger = DiagnosticLogger(tmp_path / "logs")
    valid_jpeg = _jpeg_bytes((320, 240))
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
        assert res.stream_frames_verified >= 2
        assert res.backend_link_ok is True
    finally:
        http_srv.shutdown()
        http_srv.server_close()
        stream_srv.shutdown()
        stream_srv.server_close()


def test_validate_camera_endpoints_rejects_corrupt_oversized_redirect_and_http_500(tmp_path) -> None:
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

    # 2. Oversized (> 64 KiB) JPEG
    oversized = _jpeg_bytes((320, 240)) + (b"\x00" * 70000)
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

    # 3. Redirect and HTTP 500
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
