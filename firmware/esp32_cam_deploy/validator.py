"""Live HTTP /, /capture, :81/stream JPEG/MJPEG and Esp32HttpCameraLink validation."""

from __future__ import annotations

import asyncio
import http.client
import re
import socket
import sys
import time
from dataclasses import asdict, dataclass, field
from io import BytesIO
from typing import Any

from PIL import Image

from .diagnostics import DiagnosticLogger
from .discovery import REPO_ROOT

MAX_JPEG_BYTES = 64 * 1024
EXPECTED_QVGA_SIZE = (320, 240)
_BOUNDARY_RE = re.compile(r'boundary=(?:"([^"]+)"|([^;\s]+))', re.IGNORECASE)


@dataclass(frozen=True)
class EndpointValidationResult:
    """Aggregate result of live ESP32-CAM HTTP/MJPEG and backend link validation."""

    passed: bool
    ip_address: str
    index_ok: bool
    capture_ok: bool
    capture_size_bytes: int | None
    capture_dimensions: tuple[int, int] | None
    stream_ok: bool
    stream_frames_verified: int
    backend_link_ok: bool
    backend_capture_dimensions: tuple[int, int] | None = None
    stream_url: str = ""
    capture_url: str = ""
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize validation results for structured JSON reporting."""
        return asdict(self)


def decode_and_verify_jpeg(
    payload: bytes,
    *,
    max_bytes: int = MAX_JPEG_BYTES,
    expected_size: tuple[int, int] | None = EXPECTED_QVGA_SIZE,
) -> tuple[int, int]:
    """Verify JPEG SOI/EOI markers, size bound, Pillow decode, and dimensions."""
    if not payload:
        raise ValueError("JPEG payload is empty.")
    if len(payload) > max_bytes:
        raise ValueError(f"JPEG size {len(payload)} exceeds {max_bytes} byte limit.")
    if not payload.startswith(b"\xff\xd8") or not payload.endswith(b"\xff\xd9"):
        raise ValueError("JPEG payload is missing valid SOI (FFD8) or EOI (FFD9) markers.")
    with Image.open(BytesIO(payload), formats=["JPEG"]) as img:
        img.load()
        width, height = img.size
        if width <= 0 or height <= 0:
            raise ValueError(f"Invalid decoded image dimensions: {img.size}")
        if expected_size is not None and img.size != expected_size:
            raise ValueError(f"Expected {expected_size} JPEG frame, got {img.size}.")
        return width, height


def _http_get_direct(
    host: str,
    port: int,
    path: str,
    *,
    timeout_s: float = 5.0,
    max_body_bytes: int = MAX_JPEG_BYTES + 8192,
) -> tuple[int, dict[str, str], bytes]:
    """Perform a direct, proxy-free, no-redirect HTTP/1.1 GET."""
    conn = http.client.HTTPConnection(host, port, timeout=timeout_s)
    try:
        conn.request("GET", path, headers={"Connection": "close"})
        resp = conn.getresponse()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        if 300 <= resp.status < 400:
            raise ValueError(f"Unexpected HTTP redirect ({resp.status}) from {host}:{port}{path}")
        body = resp.read(max_body_bytes + 1)
        if len(body) > max_body_bytes:
            raise ValueError(f"HTTP response body exceeded {max_body_bytes} bytes on {path}")
        return resp.status, headers, body
    finally:
        conn.close()


def _extract_boundary(content_type: str) -> bytes:
    lower = content_type.lower()
    if not lower.startswith("multipart/x-mixed-replace"):
        raise ValueError(f"Unexpected stream Content-Type: {content_type!r}")
    match = _BOUNDARY_RE.search(content_type)
    if not match:
        raise ValueError(f"Missing multipart boundary in Content-Type: {content_type!r}")
    boundary = (match.group(1) or match.group(2) or "").strip().lstrip("-")
    if not boundary:
        raise ValueError("Empty multipart boundary.")
    return boundary.encode("ascii")


def _read_stream_frames(
    host: str,
    port: int,
    path: str,
    *,
    min_frames: int = 2,
    timeout_s: float = 10.0,
    max_jpeg_bytes: int = MAX_JPEG_BYTES,
    expected_size: tuple[int, int] | None = EXPECTED_QVGA_SIZE,
) -> list[tuple[int, int]]:
    """Connect to the MJPEG stream and verify at least min_frames valid JPEG parts."""
    deadline = time.monotonic() + timeout_s
    verified_dims: list[tuple[int, int]] = []
    with socket.create_connection((host, port), timeout=timeout_s) as sock:
        sock.settimeout(timeout_s)
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Connection: close\r\n"
            "Accept: multipart/x-mixed-replace, image/jpeg\r\n\r\n"
        ).encode("ascii")
        sock.sendall(req)

        buf = bytearray()

        def fill_until(predicate: Any) -> None:
            while not predicate():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Timed out waiting for MJPEG stream data.")
                sock.settimeout(min(remaining, timeout_s))
                chunk = sock.recv(8192)
                if not chunk:
                    raise ValueError("MJPEG stream closed unexpectedly.")
                buf.extend(chunk)
                if len(buf) > max_jpeg_bytes * 4:
                    raise ValueError("MJPEG stream buffer exceeded safety bound.")

        fill_until(lambda: b"\r\n\r\n" in buf)
        head_end = buf.find(b"\r\n\r\n")
        head_lines = bytes(buf[:head_end]).split(b"\r\n")
        del buf[: head_end + 4]

        status_line = head_lines[0].decode("ascii", errors="replace")
        status_match = re.match(r"HTTP/1\.[01]\s+(\d{3})", status_line)
        if not status_match:
            raise ValueError(f"Invalid stream HTTP status line: {status_line!r}")
        status_code = int(status_match.group(1))
        if status_code != 200:
            raise ValueError(f"MJPEG stream returned HTTP {status_code}")

        headers: dict[str, str] = {}
        for raw_line in head_lines[1:]:
            name, sep, value = raw_line.partition(b":")
            if sep:
                headers[name.decode("ascii", errors="replace").strip().lower()] = value.decode(
                    "ascii", errors="replace"
                ).strip()
        boundary = _extract_boundary(headers.get("content-type", ""))
        delimiter = b"--" + boundary
        is_chunked = headers.get("transfer-encoding", "").lower() == "chunked"

        decoded = bytearray()
        chunk_eof = False

        def pump_chunks() -> None:
            nonlocal chunk_eof
            if not is_chunked:
                if buf:
                    decoded.extend(buf)
                    buf.clear()
                return
            while not chunk_eof:
                line_end = buf.find(b"\r\n")
                if line_end == -1:
                    break
                size_token = bytes(buf[:line_end]).split(b";", 1)[0].strip()
                if not size_token or not re.fullmatch(rb"[0-9A-Fa-f]{1,8}", size_token):
                    raise ValueError(f"Malformed HTTP chunk size: {size_token!r}")
                chunk_size = int(size_token, 16)
                if chunk_size > max_jpeg_bytes * 2:
                    raise ValueError("HTTP chunk size exceeds bound.")
                if chunk_size == 0:
                    trailer_end = buf.find(b"\r\n\r\n", line_end)
                    if trailer_end != -1:
                        del buf[: trailer_end + 4]
                        chunk_eof = True
                    elif buf[line_end + 2 : line_end + 4] == b"\r\n":
                        del buf[: line_end + 4]
                        chunk_eof = True
                    break
                needed = line_end + 2 + chunk_size + 2
                if len(buf) < needed:
                    break
                if buf[line_end + 2 + chunk_size : needed] != b"\r\n":
                    raise ValueError("Missing CRLF after HTTP chunk.")
                decoded.extend(buf[line_end + 2 : line_end + 2 + chunk_size])
                del buf[:needed]

        def fill_decoded(predicate: Any) -> None:
            pump_chunks()
            while not predicate():
                if chunk_eof:
                    raise ValueError("MJPEG chunked stream ended before expected frames.")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Timed out waiting for MJPEG stream data.")
                sock.settimeout(min(remaining, timeout_s))
                chunk = sock.recv(8192)
                if not chunk:
                    raise ValueError("MJPEG stream closed unexpectedly.")
                buf.extend(chunk)
                if len(buf) + len(decoded) > max_jpeg_bytes * 6:
                    raise ValueError("MJPEG stream buffer exceeded safety bound.")
                pump_chunks()

        for _ in range(min_frames):
            fill_decoded(lambda: delimiter in decoded)
            idx = decoded.find(delimiter)
            after = idx + len(delimiter)
            fill_decoded(lambda: len(decoded) >= after + 2)
            if decoded[after : after + 2] == b"\r\n":
                del decoded[: after + 2]
            elif decoded[after : after + 1] == b"\n":
                del decoded[: after + 1]
            else:
                raise ValueError("Malformed MJPEG boundary delimiter.")

            fill_decoded(lambda: b"\r\n\r\n" in decoded)
            part_head_end = decoded.find(b"\r\n\r\n")
            part_lines = bytes(decoded[:part_head_end]).split(b"\r\n")
            del decoded[: part_head_end + 4]
            part_headers: dict[str, str] = {}
            for line in part_lines:
                k, sep, v = line.partition(b":")
                if sep:
                    part_headers[k.decode("ascii", errors="replace").strip().lower()] = v.decode(
                        "ascii", errors="replace"
                    ).strip()
            part_type = part_headers.get("content-type", "").split(";")[0].strip().lower()
            if part_type != "image/jpeg":
                raise ValueError(f"Unsupported MJPEG part Content-Type: {part_type!r}")

            if "content-length" in part_headers:
                length = int(part_headers["content-length"])
                if length <= 0 or length > max_jpeg_bytes:
                    raise ValueError(f"Invalid MJPEG part Content-Length: {length}")
                fill_decoded(lambda: len(decoded) >= length)
                frame = bytes(decoded[:length])
                del decoded[:length]
            else:
                crlf_delim = b"\r\n" + delimiter
                fill_decoded(lambda: crlf_delim in decoded)
                end_idx = decoded.find(crlf_delim)
                frame = bytes(decoded[:end_idx])
                del decoded[: end_idx + 2]

            dims = decode_and_verify_jpeg(frame, max_bytes=max_jpeg_bytes, expected_size=expected_size)
            verified_dims.append(dims)

    return verified_dims


async def _verify_backend_link_async(stream_url: str, capture_url: str) -> tuple[int, int]:
    repo_str = str(REPO_ROOT)
    if repo_str not in sys.path:
        sys.path.insert(0, repo_str)
    from backend.app.esp32_http_camera import Esp32HttpCameraLink, parse_robot_camera_url
    from backend.app.simulation import BLE_TERMINAL_CAMERA_PROFILE_NAME, load_simulation

    sim = load_simulation(BLE_TERMINAL_CAMERA_PROFILE_NAME)
    assert sim is not None
    parse_robot_camera_url(capture_url)
    stream_target = parse_robot_camera_url(stream_url)
    link = Esp32HttpCameraLink(
        sim.profile,
        stream_target,
        time.monotonic,
        lambda: int(time.time() * 1000),
        max_jpeg_bytes=MAX_JPEG_BYTES,
    )
    try:
        cap = await link.capture()
        return cap.width, cap.height
    finally:
        await link.close()


def verify_backend_camera_link(stream_url: str, capture_url: str) -> tuple[int, int]:
    """Verify compatibility with backend.app.esp32_http_camera.Esp32HttpCameraLink."""
    return asyncio.run(_verify_backend_link_async(stream_url, capture_url))


def _retry_step(label: str, fn: Any, errors: list[str], *, attempts: int = 3) -> Any:
    for attempt in range(attempts):
        try:
            return fn()
        except Exception as exc:
            if attempt == attempts - 1:
                errors.append(f"{label}: {exc}")
            else:
                time.sleep(0.3)
    return None


def validate_camera_endpoints(
    ip_address: str,
    *,
    http_port: int = 80,
    stream_port: int = 81,
    logger: DiagnosticLogger | None = None,
    timeout_s: float = 8.0,
    expected_size: tuple[int, int] | None = EXPECTED_QVGA_SIZE,
) -> EndpointValidationResult:
    """Validate /, /capture, :81/stream, and backend Esp32HttpCameraLink compatibility."""
    errors: list[str] = []
    capture_url = (
        f"http://{ip_address}/capture" if http_port == 80 else f"http://{ip_address}:{http_port}/capture"
    )
    stream_url = f"http://{ip_address}:{stream_port}/stream"

    def check_index() -> bool:
        status, headers, body = _http_get_direct(ip_address, http_port, "/", timeout_s=timeout_s)
        ctype = headers.get("content-type", "").lower()
        html = body.decode("utf-8", errors="replace")
        if status != 200:
            raise ValueError(f"GET / returned HTTP {status}")
        if "text/html" not in ctype:
            raise ValueError(f"GET / returned unexpected Content-Type {ctype!r}")
        if ":81/stream" not in html or "/capture" not in html:
            raise ValueError("GET / HTML preview is missing expected :81/stream or /capture references.")
        return True

    def check_capture() -> tuple[int, tuple[int, int]]:
        status, headers, body = _http_get_direct(ip_address, http_port, "/capture", timeout_s=timeout_s)
        ctype = headers.get("content-type", "").split(";")[0].strip().lower()
        if status != 200:
            raise ValueError(f"GET /capture returned HTTP {status}")
        if ctype != "image/jpeg":
            raise ValueError(f"GET /capture returned Content-Type {ctype!r}")
        if "content-length" not in headers:
            raise ValueError("GET /capture missing Content-Length header.")
        dims = decode_and_verify_jpeg(body, max_bytes=MAX_JPEG_BYTES, expected_size=expected_size)
        return len(body), dims

    def check_stream() -> int:
        dims_list = _read_stream_frames(
            ip_address,
            stream_port,
            "/stream",
            min_frames=2,
            timeout_s=timeout_s,
            expected_size=expected_size,
        )
        return len(dims_list)

    index_ok = bool(_retry_step("GET /", check_index, errors))
    cap_res = _retry_step("GET /capture", check_capture, errors)
    capture_ok = cap_res is not None
    capture_size: int | None = cap_res[0] if cap_res is not None else None
    capture_dims: tuple[int, int] | None = cap_res[1] if cap_res is not None else None
    stream_frames = _retry_step(f"GET :{stream_port}/stream", check_stream, errors) or 0
    stream_ok = stream_frames >= 2

    backend_ok = False
    backend_dims: tuple[int, int] | None = None
    if stream_ok or capture_ok:
        try:
            backend_dims = verify_backend_camera_link(stream_url, capture_url)
            backend_ok = True
        except Exception as exc:
            errors.append(f"Esp32HttpCameraLink: {exc}")

    passed = index_ok and capture_ok and stream_ok and backend_ok
    result = EndpointValidationResult(
        passed=passed,
        ip_address=ip_address,
        index_ok=index_ok,
        capture_ok=capture_ok,
        capture_size_bytes=capture_size,
        capture_dimensions=capture_dims,
        stream_ok=stream_ok,
        stream_frames_verified=stream_frames,
        backend_link_ok=backend_ok,
        backend_capture_dimensions=backend_dims,
        stream_url=stream_url,
        capture_url=capture_url,
        errors=errors,
    )
    if logger is not None:
        logger.log(
            "endpoint_http",
            "validated" if passed else "failed",
            "Live HTTP/MJPEG and backend link validation complete.",
            level="INFO" if passed else "ERROR",
            details=result.to_dict(),
        )
    return result
