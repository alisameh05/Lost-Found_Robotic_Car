"""Live HTTP /, /capture, :81/stream JPEG/MJPEG and Esp32HttpCameraLink validation."""

from __future__ import annotations

import asyncio
import http.client
import json
import re
import socket
import statistics
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from io import BytesIO
from secrets import token_hex
from typing import Any, TypeVar

from PIL import Image

from .diagnostics import DiagnosticLogger
from .discovery import REPO_ROOT

MAX_JPEG_BYTES = 120 * 1024
EXPECTED_VGA_SIZE = (640, 480)
_BOUNDARY_RE = re.compile(r'boundary=(?:"([^"]+)"|([^;\s]+))', re.IGNORECASE)
_INDEX_PID_RE = re.compile(r"Sensor PID:\s*(0x[0-9a-fA-F]+)", re.IGNORECASE)
_INDEX_RES_RE = re.compile(r"Resolution:\s*(\d+x\d+)", re.IGNORECASE)
_INDEX_QUALITY_RE = re.compile(r"JPEG quality:\s*(\d+)", re.IGNORECASE)
_INDEX_PSRAM_RE = re.compile(r"PSRAM:\s*(yes|no)", re.IGNORECASE)
_INDEX_BOOT_ID_RE = re.compile(r"Boot ID:\s*([0-9a-fA-F]{32})", re.IGNORECASE)
_BOOT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_UINT_RE = re.compile(r"^(?:0|[1-9][0-9]{0,18})$")
_T = TypeVar("_T")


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
    stream_fps: float | None = None
    stream_frame_min_bytes: int | None = None
    stream_frame_median_bytes: float | None = None
    stream_frame_max_bytes: int | None = None
    clock_ok: bool = False
    clock_boot_id: str | None = None
    clock_rtt_min_us: int | None = None
    clock_rtt_median_us: float | None = None
    clock_rtt_max_us: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize validation results for structured JSON reporting."""
        return asdict(self)


def decode_and_verify_jpeg(
    payload: bytes,
    *,
    max_bytes: int = MAX_JPEG_BYTES,
    expected_size: tuple[int, int] | None = EXPECTED_VGA_SIZE,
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
    req_headers: Mapping[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Perform a direct, proxy-free, no-redirect HTTP/1.1 GET."""
    conn = http.client.HTTPConnection(host, port, timeout=timeout_s)
    try:
        headers_to_send = {"Connection": "close"}
        if req_headers:
            headers_to_send.update(req_headers)
        conn.request("GET", path, headers=headers_to_send)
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


def _parse_frame_clock_headers(
    headers: Mapping[str, str],
    *,
    expected_boot_id: str | None = None,
) -> tuple[str, int, int]:
    """Validate X-LAF-Boot-Id, X-LAF-Capture-Seq, and X-LAF-Capture-Us frame headers."""
    boot_id = headers.get("x-laf-boot-id", "")
    if not _BOOT_ID_RE.fullmatch(boot_id):
        raise ValueError(f"Missing or malformed X-LAF-Boot-Id header: {boot_id!r}")
    if expected_boot_id is not None and boot_id != expected_boot_id:
        raise ValueError(f"X-LAF-Boot-Id {boot_id} does not match expected {expected_boot_id}")
    seq_raw = headers.get("x-laf-capture-seq", "")
    if not _UINT_RE.fullmatch(seq_raw) or int(seq_raw) < 1:
        raise ValueError(f"Missing or invalid X-LAF-Capture-Seq header: {seq_raw!r}")
    us_raw = headers.get("x-laf-capture-us", "")
    if not _UINT_RE.fullmatch(us_raw):
        raise ValueError(f"Missing or invalid X-LAF-Capture-Us header: {us_raw!r}")
    return boot_id, int(seq_raw), int(us_raw)


def _check_clock_samples(
    host: str,
    port: int,
    *,
    samples: int = 3,
    timeout_s: float = 5.0,
    expected_boot_id: str | None = None,
) -> tuple[str, list[int]]:
    """Probe GET /clock multiple times and return (boot_id, measured_rtts_us)."""
    seen_boot: str | None = expected_boot_id
    prev_rx = -1
    prev_tx = -1
    rtts_us: list[int] = []
    for _ in range(samples):
        nonce = token_hex(16)
        t0 = time.perf_counter()
        status, headers, body = _http_get_direct(
            host,
            port,
            "/clock",
            timeout_s=timeout_s,
            max_body_bytes=4096,
            req_headers={"X-LAF-Request": nonce},
        )
        t1 = time.perf_counter()
        rtt_us = max(1, round((t1 - t0) * 1_000_000))
        if status != 200:
            raise ValueError(f"GET /clock returned HTTP {status}")
        ctype = headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise ValueError(f"GET /clock returned Content-Type {ctype!r}")
        if headers.get("x-laf-request") != nonce:
            raise ValueError("GET /clock did not echo matching X-LAF-Request")
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("GET /clock returned invalid JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("GET /clock response must be a JSON object")
        boot_id = payload.get("boot_id")
        rx_us = payload.get("camera_rx_us")
        tx_us = payload.get("camera_tx_us")
        if not isinstance(boot_id, str) or not _BOOT_ID_RE.fullmatch(boot_id):
            raise ValueError(f"GET /clock returned invalid boot_id: {boot_id!r}")
        if type(rx_us) is not int or type(tx_us) is not int or rx_us < 0 or tx_us < rx_us:
            raise ValueError(f"GET /clock returned invalid timestamps: rx={rx_us!r}, tx={tx_us!r}")
        if (
            headers.get("x-laf-boot-id") != boot_id
            or headers.get("x-laf-clock-rx-us") != str(rx_us)
            or headers.get("x-laf-clock-tx-us") != str(tx_us)
        ):
            raise ValueError("GET /clock headers do not match JSON body")
        if seen_boot is not None and boot_id != seen_boot:
            raise ValueError(f"GET /clock boot_id {boot_id} does not match expected {seen_boot}")
        if rx_us < prev_rx or tx_us < prev_tx:
            raise ValueError("GET /clock timestamps regressed across probes")
        seen_boot = boot_id
        prev_rx, prev_tx = rx_us, tx_us
        rtts_us.append(rtt_us)
    assert seen_boot is not None
    return seen_boot, rtts_us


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


class _SocketStreamReader:
    """Buffered HTTP/1.1 stream reader supporting raw and Transfer-Encoding: chunked bodies."""

    def __init__(self, sock: socket.socket, *, deadline: float, timeout_s: float, max_bytes: int) -> None:
        self._sock = sock
        self._deadline = deadline
        self._timeout_s = timeout_s
        self._max_bytes = max_bytes
        self.raw = bytearray()
        self.body = bytearray()
        self.chunked = False
        self.eof = False

    def _recv_more(self) -> None:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Timed out waiting for MJPEG stream data.")
        self._sock.settimeout(min(remaining, self._timeout_s))
        chunk = self._sock.recv(8192)
        if not chunk:
            self.eof = True
            raise ValueError("MJPEG stream closed unexpectedly.")
        self.raw.extend(chunk)
        if len(self.raw) > self._max_bytes:
            raise ValueError("MJPEG stream raw buffer exceeded safety bound.")

    def read_http_head(self) -> tuple[int, dict[str, str]]:
        while b"\r\n\r\n" not in self.raw:
            self._recv_more()
        head_end = self.raw.find(b"\r\n\r\n")
        head_lines = bytes(self.raw[:head_end]).split(b"\r\n")
        del self.raw[: head_end + 4]

        status_line = head_lines[0].decode("ascii", errors="replace")
        status_match = re.match(r"HTTP/1\.[01]\s+(\d{3})", status_line)
        if not status_match:
            raise ValueError(f"Invalid stream HTTP status line: {status_line!r}")
        headers: dict[str, str] = {}
        for raw_line in head_lines[1:]:
            name, sep, value = raw_line.partition(b":")
            if sep:
                headers[name.decode("ascii", errors="replace").strip().lower()] = value.decode(
                    "ascii", errors="replace"
                ).strip()
        self.chunked = headers.get("transfer-encoding", "").lower() == "chunked"
        if not self.chunked and self.raw:
            self.body.extend(self.raw)
            self.raw.clear()
        return int(status_match.group(1)), headers

    def _decode_available_chunks(self) -> bool:
        progressed = False
        while True:
            eol = self.raw.find(b"\r\n")
            if eol == -1:
                break
            size_tok = bytes(self.raw[:eol]).split(b";", 1)[0].strip()
            if not re.fullmatch(rb"[0-9A-Fa-f]{1,8}", size_tok):
                raise ValueError(f"Malformed HTTP chunk size in stream: {size_tok!r}")
            chunk_size = int(size_tok, 16)
            if chunk_size == 0:
                if len(self.raw) < eol + 4:
                    break
                del self.raw[: eol + 4]
                self.eof = True
                return True
            needed = eol + 2 + chunk_size + 2
            if len(self.raw) < needed:
                break
            payload = bytes(self.raw[eol + 2 : eol + 2 + chunk_size])
            if self.raw[eol + 2 + chunk_size : needed] != b"\r\n":
                raise ValueError("Missing CRLF after HTTP chunk in stream.")
            del self.raw[:needed]
            self.body.extend(payload)
            progressed = True
        return progressed

    def fill_body(self, min_bytes: int | None = None, *, needle: bytes | None = None) -> None:
        while True:
            if self.chunked:
                self._decode_available_chunks()
            has_len = min_bytes is not None and len(self.body) >= min_bytes
            has_needle = needle is not None and needle in self.body
            if (min_bytes is None or has_len) and (needle is None or has_needle):
                return
            if self.eof:
                raise ValueError("MJPEG stream ended before expected frame data.")
            self._recv_more()
            if not self.chunked:
                self.body.extend(self.raw)
                self.raw.clear()
            if len(self.body) > self._max_bytes:
                raise ValueError("MJPEG stream buffer exceeded safety bound.")


def _read_stream_frames(
    host: str,
    port: int,
    path: str,
    *,
    min_frames: int = 5,
    timeout_s: float = 10.0,
    max_jpeg_bytes: int = MAX_JPEG_BYTES,
    expected_size: tuple[int, int] | None = EXPECTED_VGA_SIZE,
    expected_boot_id: str | None = None,
) -> tuple[list[tuple[int, int]], list[int], float]:
    """Connect to the MJPEG stream, verify at least min_frames JPEG parts, and measure FPS/sizes."""
    stream_started = time.monotonic()
    deadline = stream_started + timeout_s
    verified_dims: list[tuple[int, int]] = []
    frame_sizes: list[int] = []
    frame_times: list[float] = []
    seen_boot_id = expected_boot_id
    prev_seq = 0
    prev_us = -1
    with socket.create_connection((host, port), timeout=timeout_s) as sock:
        sock.settimeout(timeout_s)
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Connection: close\r\n"
            "Accept: multipart/x-mixed-replace, image/jpeg\r\n\r\n"
        ).encode("ascii")
        sock.sendall(req)

        reader = _SocketStreamReader(sock, deadline=deadline, timeout_s=timeout_s, max_bytes=max_jpeg_bytes * 4)
        status_code, headers = reader.read_http_head()
        if status_code != 200:
            raise ValueError(f"MJPEG stream returned HTTP {status_code}")

        boundary = _extract_boundary(headers.get("content-type", ""))
        delimiter = b"--" + boundary
        buf = reader.body

        for _ in range(min_frames):
            reader.fill_body(needle=delimiter)
            idx = buf.find(delimiter)
            after = idx + len(delimiter)
            reader.fill_body(min_bytes=after + 2)
            if buf[after : after + 2] == b"\r\n":
                del buf[: after + 2]
            elif buf[after : after + 1] == b"\n":
                del buf[: after + 1]
            else:
                raise ValueError("Malformed MJPEG boundary delimiter.")

            reader.fill_body(needle=b"\r\n\r\n")
            part_head_end = buf.find(b"\r\n\r\n")
            part_lines = bytes(buf[:part_head_end]).split(b"\r\n")
            del buf[: part_head_end + 4]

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
            part_boot, part_seq, part_us = _parse_frame_clock_headers(
                part_headers,
                expected_boot_id=seen_boot_id,
            )
            if part_seq <= prev_seq or part_us <= prev_us:
                raise ValueError(
                    f"MJPEG part sequence/timestamp did not strictly increase: "
                    f"({part_seq}, {part_us}) after ({prev_seq}, {prev_us})"
                )
            seen_boot_id = part_boot
            prev_seq, prev_us = part_seq, part_us

            if "content-length" in part_headers:
                length = int(part_headers["content-length"])
                if length <= 0 or length > max_jpeg_bytes:
                    raise ValueError(f"Invalid MJPEG part Content-Length: {length}")
                reader.fill_body(min_bytes=length)
                frame = bytes(buf[:length])
                del buf[:length]
            else:
                crlf_delim = b"\r\n" + delimiter
                reader.fill_body(needle=crlf_delim)
                end_idx = buf.find(crlf_delim)
                frame = bytes(buf[:end_idx])
                del buf[: end_idx + 2]

            verified_dims.append(
                decode_and_verify_jpeg(frame, max_bytes=max_jpeg_bytes, expected_size=expected_size)
            )
            frame_sizes.append(len(frame))
            frame_times.append(time.monotonic())

    span = frame_times[-1] - frame_times[0] if len(frame_times) >= 2 else 0.0
    if span <= 0:
        span = max((frame_times[-1] - stream_started) if frame_times else 0.0, 1e-6)
    fps = round((len(frame_times) - 1) / span, 2) if len(frame_times) >= 2 else 0.0
    return verified_dims, frame_sizes, fps


async def _verify_backend_link_async(stream_url: str, capture_url: str) -> tuple[int, int]:
    repo_str = str(REPO_ROOT)
    if repo_str not in sys.path:
        sys.path.insert(0, repo_str)
    from backend.app.esp32_http_camera import Esp32HttpCameraLink, parse_robot_camera_url
    from backend.app.simulation import BLE_TERMINAL_CAMERA_PROFILE_NAME, load_simulation

    sim = load_simulation(BLE_TERMINAL_CAMERA_PROFILE_NAME)
    assert sim is not None
    capture_target = parse_robot_camera_url(capture_url)
    stream_target = parse_robot_camera_url(stream_url)
    link = Esp32HttpCameraLink(
        sim.profile,
        stream_target,
        time.perf_counter,
        lambda: int(time.time() * 1000),
        max_jpeg_bytes=MAX_JPEG_BYTES,
        clock_port=capture_target.port,
    )
    try:
        await link.synchronize()
        cap = await link.capture()
        return cap.width, cap.height
    finally:
        await link.close()


def verify_backend_camera_link(stream_url: str, capture_url: str) -> tuple[int, int]:
    """Verify compatibility with backend.app.esp32_http_camera.Esp32HttpCameraLink."""
    return asyncio.run(_verify_backend_link_async(stream_url, capture_url))


def _retry_step(label: str, fn: Callable[[], _T], errors: list[str], *, attempts: int = 3) -> _T | None:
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
    expected_size: tuple[int, int] | None = EXPECTED_VGA_SIZE,
    stream_sample_frames: int = 5,
) -> EndpointValidationResult:
    """Validate /, /capture, :81/stream, and backend Esp32HttpCameraLink compatibility."""
    errors: list[str] = []
    capture_url = (
        f"http://{ip_address}/capture" if http_port == 80 else f"http://{ip_address}:{http_port}/capture"
    )
    stream_url = f"http://{ip_address}:{stream_port}/stream"

    def check_index() -> str:
        status, headers, body = _http_get_direct(ip_address, http_port, "/", timeout_s=timeout_s)
        ctype = headers.get("content-type", "").lower()
        html = body.decode("utf-8", errors="replace")
        if status != 200:
            raise ValueError(f"GET / returned HTTP {status}")
        if "text/html" not in ctype:
            raise ValueError(f"GET / returned unexpected Content-Type {ctype!r}")
        if ":81/stream" not in html or "/capture" not in html:
            raise ValueError("GET / HTML preview is missing expected :81/stream or /capture references.")
        text = re.sub(r"<[^>]+>", " ", html)
        missing_fields: list[str] = []
        if not _INDEX_PID_RE.search(text):
            missing_fields.append("Sensor PID")
        res_match = _INDEX_RES_RE.search(text)
        if not res_match:
            missing_fields.append("Resolution")
        if not _INDEX_QUALITY_RE.search(text):
            missing_fields.append("JPEG quality")
        if not _INDEX_PSRAM_RE.search(text):
            missing_fields.append("PSRAM")
        boot_match = _INDEX_BOOT_ID_RE.search(text)
        if not boot_match:
            missing_fields.append("Boot ID")
        if missing_fields:
            raise ValueError(f"GET / HTML preview is missing status fields: {', '.join(missing_fields)}")
        if expected_size is not None:
            assert res_match is not None
            expected_res = f"{expected_size[0]}x{expected_size[1]}"
            if res_match.group(1).lower() != expected_res:
                raise ValueError(f"GET / reported resolution {res_match.group(1)}, expected {expected_res}.")
        assert boot_match is not None
        return boot_match.group(1).lower()

    index_boot_id = _retry_step("GET /", check_index, errors)
    index_ok = index_boot_id is not None

    clock_res = _retry_step(
        "GET /clock",
        lambda: _check_clock_samples(
            ip_address,
            http_port,
            timeout_s=timeout_s,
            expected_boot_id=index_boot_id,
        ),
        errors,
    )
    clock_ok = clock_res is not None
    clock_boot_id = clock_res[0] if clock_res is not None else None
    clock_rtts = clock_res[1] if clock_res is not None else []
    expected_boot_id = clock_boot_id or index_boot_id

    def check_capture() -> tuple[int, tuple[int, int]]:
        status, headers, body = _http_get_direct(ip_address, http_port, "/capture", timeout_s=timeout_s)
        ctype = headers.get("content-type", "").split(";")[0].strip().lower()
        if status != 200:
            raise ValueError(f"GET /capture returned HTTP {status}")
        if ctype != "image/jpeg":
            raise ValueError(f"GET /capture returned Content-Type {ctype!r}")
        if "content-length" not in headers:
            raise ValueError("GET /capture missing Content-Length header.")
        _parse_frame_clock_headers(headers, expected_boot_id=expected_boot_id)
        dims = decode_and_verify_jpeg(body, max_bytes=MAX_JPEG_BYTES, expected_size=expected_size)
        return len(body), dims

    capture_res = _retry_step("GET /capture", check_capture, errors)
    capture_ok = capture_res is not None
    capture_size = capture_res[0] if capture_res is not None else None
    capture_dims = capture_res[1] if capture_res is not None else None

    stream_res = _retry_step(
        f"GET :{stream_port}/stream",
        lambda: _read_stream_frames(
            ip_address,
            stream_port,
            "/stream",
            min_frames=stream_sample_frames,
            timeout_s=timeout_s,
            expected_size=expected_size,
            expected_boot_id=expected_boot_id,
        ),
        errors,
    )
    dims_list = stream_res[0] if stream_res is not None else []
    stream_sizes = stream_res[1] if stream_res is not None else []
    stream_fps = stream_res[2] if stream_res is not None else None
    stream_frames = len(dims_list)
    stream_ok = stream_frames >= stream_sample_frames

    backend_dims: tuple[int, int] | None = None
    backend_ok = False
    if clock_ok and (stream_ok or capture_ok):
        backend_dims = _retry_step(
            "Esp32HttpCameraLink",
            lambda: verify_backend_camera_link(stream_url, capture_url),
            errors,
        )
        backend_ok = backend_dims is not None

    passed = index_ok and clock_ok and capture_ok and stream_ok and backend_ok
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
        stream_fps=stream_fps,
        stream_frame_min_bytes=min(stream_sizes) if stream_sizes else None,
        stream_frame_median_bytes=float(statistics.median(stream_sizes)) if stream_sizes else None,
        stream_frame_max_bytes=max(stream_sizes) if stream_sizes else None,
        clock_ok=clock_ok,
        clock_boot_id=clock_boot_id,
        clock_rtt_min_us=min(clock_rtts) if clock_rtts else None,
        clock_rtt_median_us=float(statistics.median(clock_rtts)) if clock_rtts else None,
        clock_rtt_max_us=max(clock_rtts) if clock_rtts else None,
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
