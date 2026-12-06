"""Bounded local HTTP/MJPEG camera adapter for Arduino IDE ESP32-CAM streams."""

import asyncio
import ipaddress
import json
import math
import re
import socket
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from secrets import token_hex, token_urlsafe
from urllib.parse import urlsplit

from .camera_link import HEX_ID, CameraFault, ClockEstimate, drift_us
from .registration_input import SAFE_INTEGER
from .simulation import Capture, QualificationProfile, validate_jpeg_header

MAX_HEADER_BYTES = 4096
MAX_CLOCK_BODY_BYTES = 1024
CAPTURE_PACE_SECONDS = 0.05
HEADER_NAME = re.compile(rb"[A-Za-z0-9-]+")
HOSTNAME_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
CONTENT_LENGTH_RE = re.compile(r"0|[1-9][0-9]{0,15}")
SINGLE_VALUE_HEADERS = frozenset({
    "content-type",
    "content-length",
    "transfer-encoding",
    "content-encoding",
    "x-laf-boot-id",
    "x-laf-capture-seq",
    "x-laf-capture-us",
    "x-laf-clock-rx-us",
    "x-laf-clock-tx-us",
    "x-laf-request",
})
ALLOWED_IPV4_NETWORKS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("169.254.0.0/16"),
    ipaddress.IPv4Network("127.0.0.0/8"),
)


class HttpCameraFault(ValueError):
    def __init__(self, detail: str, *, incompatible: bool = False, epoch_changed: bool = False):
        super().__init__(detail)
        self.incompatible = incompatible
        self.epoch_changed = epoch_changed


@dataclass(frozen=True)
class RobotCameraTarget:
    url: str
    host: str
    port: int
    target: str


def _is_allowed_ipv4(address: ipaddress.IPv4Address) -> bool:
    return any(address in network for network in ALLOWED_IPV4_NETWORKS)


def parse_robot_camera_url(raw: str) -> RobotCameraTarget:
    if not isinstance(raw, str) or not raw:
        raise ValueError("LAF_ROBOT_CAMERA_URL must be a non-empty HTTP URL.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError("LAF_ROBOT_CAMERA_URL must not contain control characters.")
    cleaned = raw.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        raise ValueError("LAF_ROBOT_CAMERA_URL must not contain whitespace.")
    if "#" in cleaned:
        raise ValueError("LAF_ROBOT_CAMERA_URL must not contain a URL fragment.")

    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() != "http":
        raise ValueError("LAF_ROBOT_CAMERA_URL must use the http:// scheme.")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("LAF_ROBOT_CAMERA_URL must not contain embedded credentials.")

    host = parsed.hostname
    if not host:
        raise ValueError("LAF_ROBOT_CAMERA_URL must include a host.")
    port = parsed.port if parsed.port is not None else 80
    if not 1 <= port <= 65535:
        raise ValueError("LAF_ROBOT_CAMERA_URL port must be between 1 and 65535.")

    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        normalized_host = host.rstrip(".").lower()
        labels = normalized_host.split(".")
        if (
            not normalized_host.endswith(".local")
            or len(labels) < 2
            or not all(HOSTNAME_LABEL.fullmatch(label) for label in labels)
        ):
            raise ValueError(
                "LAF_ROBOT_CAMERA_URL host must be a private/loopback IPv4 address or .local mDNS hostname."
            ) from None
        host_for_url = normalized_host
    else:
        if not isinstance(ip_obj, ipaddress.IPv4Address) or not _is_allowed_ipv4(ip_obj):
            raise ValueError(
                "LAF_ROBOT_CAMERA_URL host must be a private RFC1918, link-local, or loopback IPv4 address."
            )
        host_for_url = str(ip_obj)

    request_target = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    normalized_url = f"http://{host_for_url}:{port}{request_target}" if parsed.port is not None else f"http://{host_for_url}{request_target}"
    return RobotCameraTarget(url=normalized_url, host=host_for_url, port=port, target=request_target)


def _parse_headers(lines: list[bytes]) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in lines:
        name, separator, value = line.partition(b":")
        key = name.decode("ascii", errors="replace").lower()
        if (
            not HEADER_NAME.fullmatch(name)
            or not separator
            or any(byte < 32 or byte > 126 for byte in value)
        ):
            raise HttpCameraFault("Invalid camera response header", incompatible=True)
        decoded = value.decode("ascii").strip(" \t")
        if key in fields:
            if key in SINGLE_VALUE_HEADERS:
                raise HttpCameraFault(f"Duplicate camera response header: {key}", incompatible=True)
            fields[key] = f"{fields[key]}, {decoded}"
        else:
            fields[key] = decoded
    return fields


def _parse_http_head(raw: bytes) -> tuple[int, dict[str, str]]:
    lines = raw.split(b"\r\n")
    status_line = lines[0]
    match = re.fullmatch(rb"HTTP/1\.[01] ([1-5][0-9]{2})(?: [ -~]*)?", status_line)
    if match is None:
        raise HttpCameraFault("Invalid HTTP status line from camera", incompatible=True)
    fields = _parse_headers(lines[1:])
    encoding = fields.get("content-encoding", "").lower()
    if encoding and encoding != "identity":
        raise HttpCameraFault("Camera content-encoding is unsupported", incompatible=True)
    return int(match[1]), fields


def _parse_media_type(header_value: str) -> tuple[str, dict[str, str]]:
    parts = [part.strip() for part in header_value.split(";") if part.strip()]
    if not parts:
        return "", {}
    media_type = parts[0].lower()
    params: dict[str, str] = {}
    for part in parts[1:]:
        key, sep, value = part.partition("=")
        if not sep:
            continue
        k = key.strip().lower()
        v = value.strip()
        if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
            v = v[1:-1]
        params[k] = v
    return media_type, params


def _normalize_boundary(raw_boundary: str) -> bytes:
    cleaned = raw_boundary.strip().removeprefix("--")
    if (
        not cleaned
        or len(cleaned) > 128
        or not cleaned.isascii()
        or any(ord(ch) < 33 or ord(ch) > 126 for ch in cleaned)
    ):
        raise HttpCameraFault("Invalid multipart boundary from camera", incompatible=True)
    return cleaned.encode("ascii")


def _parse_content_length(raw: str, max_bytes: int) -> int:
    if not CONTENT_LENGTH_RE.fullmatch(raw):
        raise HttpCameraFault("Invalid Content-Length from camera", incompatible=True)
    size = int(raw)
    if size <= 0 or size > max_bytes:
        raise HttpCameraFault("Camera JPEG exceeds maximum size")
    return size


def _parse_unsigned(raw: str | None, *, minimum: int = 0, maximum: int = SAFE_INTEGER, label: str = "integer") -> int:
    if raw is None or not CONTENT_LENGTH_RE.fullmatch(raw):
        raise HttpCameraFault(f"Invalid camera {label}", incompatible=True)
    value = int(raw)
    if not minimum <= value <= maximum:
        raise HttpCameraFault(f"Out-of-range camera {label}", incompatible=True)
    return value


def _strict_object_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj: dict[str, object] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key: {key}")
        obj[key] = value
    return obj


def _parse_clock_json(raw: bytes) -> dict[str, object]:
    try:
        text = raw.decode("utf-8", errors="strict")
        parsed = json.loads(
            text,
            object_pairs_hook=_strict_object_pairs,
            parse_constant=lambda _: (_ for _ in ()).throw(ValueError("Nonfinite JSON")),
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise HttpCameraFault("Malformed JSON in camera /clock response", incompatible=True) from exc
    if not isinstance(parsed, dict):
        raise HttpCameraFault("Camera /clock response must be a JSON object", incompatible=True)
    return parsed


class _StreamBuffer:
    def __init__(self, reader: asyncio.StreamReader, *, chunked: bool, max_chunk_bytes: int):
        self.reader = reader
        self.chunked = chunked
        self.max_chunk_bytes = max_chunk_bytes
        self.buf = bytearray()
        self.eof = False

    async def fill(self) -> bool:
        if self.eof:
            return False
        if not self.chunked:
            chunk = await self.reader.read(16384)
            if not chunk:
                self.eof = True
                return False
            self.buf.extend(chunk)
            return True

        try:
            line = await self.reader.readuntil(b"\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
            raise HttpCameraFault("Incomplete HTTP chunk header from camera") from exc
        if len(line) > 128:
            raise HttpCameraFault("Oversized HTTP chunk header from camera")
        size_token = line[:-2].split(b";", 1)[0].strip()
        if not size_token or not re.fullmatch(rb"[0-9A-Fa-f]{1,8}", size_token):
            raise HttpCameraFault("Malformed HTTP chunk size from camera")
        chunk_size = int(size_token, 16)
        if chunk_size > self.max_chunk_bytes:
            raise HttpCameraFault("Camera HTTP chunk exceeds maximum size")
        if chunk_size == 0:
            while True:
                try:
                    trailer = await self.reader.readuntil(b"\r\n")
                except (asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
                    raise HttpCameraFault("Malformed HTTP chunk trailer from camera") from exc
                if trailer == b"\r\n":
                    break
            self.eof = True
            return False
        try:
            data = await self.reader.readexactly(chunk_size)
            crlf = await self.reader.readexactly(2)
        except asyncio.IncompleteReadError as exc:
            raise HttpCameraFault("Truncated HTTP chunk from camera") from exc
        if crlf != b"\r\n":
            raise HttpCameraFault("Missing CRLF after HTTP chunk from camera")
        self.buf.extend(data)
        return True


class Esp32HttpCameraLink:
    def __init__(
        self,
        profile: QualificationProfile,
        target: RobotCameraTarget,
        monotonic: Callable[[], float],
        utc: Callable[[], int],
        *,
        max_jpeg_bytes: int | None = None,
        clock_port: int | None = None,
    ):
        self.profile = profile
        self.target = target
        self.clock_port = (80 if target.port == 81 else target.port) if clock_port is None else clock_port
        if not 1 <= self.clock_port <= 65535:
            raise ValueError("clock_port must be between 1 and 65535.")
        self.monotonic = monotonic
        self.utc = utc
        profile_limit = profile.bound("max_frame_bytes") - profile.bound("max_header_bytes") - 4
        self.max_jpeg_bytes = min(profile_limit, max_jpeg_bytes) if max_jpeg_bytes is not None else profile_limit
        self._estimate: ClockEstimate | None = None
        self._boot_id: str | None = None
        self._stream_epoch: str | None = None
        self._needs_epoch_rotation = False
        self._sequence = 0
        self._last_source_us = -1
        self._last_capture_at: float | None = None

        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._stream_buffer: _StreamBuffer | None = None
        self._stream_boundary: bytes | None = None

    @property
    def stream_epoch(self) -> str | None:
        return self._stream_epoch

    @property
    def clock_epoch(self) -> str | None:
        return self._boot_id

    @property
    def clock_deadline(self) -> float:
        if self._estimate is None:
            return -math.inf
        return (self._estimate.received_us + self.profile.bound("camera_sync_interval_ms") * 1000) / 1_000_000

    def sync_due(self) -> bool:
        now = self.monotonic()
        if now >= self.clock_deadline - self.profile.bound("camera_sync_interval_ms") / 2000:
            return True
        estimate = self._estimate
        assert estimate is not None
        elapsed_us = max(0, math.ceil(now * 1_000_000) - estimate.received_us)
        projected = (estimate.offset_high_us - estimate.offset_low_us) + 2 * drift_us(elapsed_us + 100_000)
        return projected >= self.profile.bound("clock_uncertainty_limit_us")

    async def close(self) -> None:
        writer, self._writer = self._writer, None
        self._reader = None
        self._stream_buffer = None
        self._stream_boundary = None
        if writer is not None:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
            except (OSError, TimeoutError):
                pass

    async def reset(self) -> None:
        self._needs_epoch_rotation = True
        await self.close()

    def _active_stream_epoch(self) -> str:
        if self._stream_epoch is None or self._needs_epoch_rotation:
            self._stream_epoch = token_urlsafe(18)
            self._needs_epoch_rotation = False
        return self._stream_epoch

    async def _open_checked_socket(
        self,
        host: str,
        port: int,
        request: bytes,
        *,
        stream_limit: int,
        before_write: Callable[[], None] | None = None,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        reader, writer = await asyncio.open_connection(
            host,
            port,
            family=socket.AF_INET,
            limit=stream_limit,
        )
        peer = writer.get_extra_info("peername")
        if not isinstance(peer, tuple) or not peer:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
            except (OSError, TimeoutError):
                pass
            raise HttpCameraFault("Camera peer address is unavailable", incompatible=True)
        try:
            peer_ip = ipaddress.IPv4Address(peer[0])
        except ValueError as exc:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
            except (OSError, TimeoutError):
                pass
            raise HttpCameraFault("Camera peer address is not IPv4", incompatible=True) from exc
        if not _is_allowed_ipv4(peer_ip):
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
            except (OSError, TimeoutError):
                pass
            raise HttpCameraFault("Camera peer resolved outside private local networks", incompatible=True)

        if before_write is not None:
            before_write()
        sock = writer.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        writer.write(request)
        await writer.drain()
        return reader, writer

    async def _open_socket(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        request = (
            f"GET {self.target.target} HTTP/1.1\r\n"
            f"Host: {self.target.host}:{self.target.port}\r\n"
            "Connection: close\r\n"
            "Accept: multipart/x-mixed-replace, image/jpeg\r\n\r\n"
        ).encode("ascii")
        return await self._open_checked_socket(
            self.target.host,
            self.target.port,
            request,
            stream_limit=max(65536, self.max_jpeg_bytes + MAX_HEADER_BYTES),
        )

    async def _read_http_head(self, reader: asyncio.StreamReader) -> tuple[int, dict[str, str]]:
        lines: list[bytes] = []
        total_bytes = 0
        while True:
            try:
                line = await reader.readuntil(b"\r\n")
            except asyncio.LimitOverrunError as exc:
                raise HttpCameraFault("Camera HTTP response header exceeds bound") from exc
            except asyncio.IncompleteReadError as exc:
                raise HttpCameraFault("Camera HTTP response header was incomplete") from exc
            total_bytes += len(line)
            if total_bytes > MAX_HEADER_BYTES:
                raise HttpCameraFault("Camera HTTP response header exceeds bound")
            if line == b"\r\n":
                break
            lines.append(line[:-2])
        if not lines:
            raise HttpCameraFault("Camera HTTP response header was incomplete")
        return _parse_http_head(b"\r\n".join(lines))

    async def _read_bounded_body(
        self, reader: asyncio.StreamReader, headers: Mapping[str, str], max_bytes: int,
    ) -> bytes:
        transfer = headers.get("transfer-encoding", "").lower()
        if transfer:
            if transfer != "chunked":
                raise HttpCameraFault("Unsupported Transfer-Encoding from camera", incompatible=True)
            stream = _StreamBuffer(reader, chunked=True, max_chunk_bytes=max_bytes + MAX_HEADER_BYTES)
            while not stream.eof:
                await stream.fill()
                if len(stream.buf) > max_bytes:
                    raise HttpCameraFault("Camera response exceeds maximum size")
            if not stream.buf:
                raise HttpCameraFault("Empty response body from camera")
            return bytes(stream.buf)

        size = _parse_content_length(headers.get("content-length", ""), max_bytes)
        try:
            return await reader.readexactly(size)
        except asyncio.IncompleteReadError as exc:
            raise HttpCameraFault("Camera response body was truncated") from exc

    async def synchronize(self) -> bool:
        nonce = token_hex(16)
        limit = self.profile.bound("camera_sync_max_rtt_us")
        request = (
            "GET /clock HTTP/1.1\r\n"
            f"Host: {self.target.host}:{self.clock_port}\r\n"
            "Connection: close\r\n"
            f"X-LAF-Request: {nonce}\r\n\r\n"
        ).encode("ascii")
        writer: asyncio.StreamWriter | None = None
        sent_us = 0

        def mark_sent() -> None:
            nonlocal sent_us
            sent_us = math.floor(self.monotonic() * 1_000_000)

        # Windows event-loop time() uses 15.6 ms monotonic ticks; keep socket timeout above two ticks
        # while enforcing the exact microsecond RTT bound via self.monotonic().
        socket_timeout = max(0.05, limit / 1_000_000)
        try:
            async with asyncio.timeout(socket_timeout):
                reader, writer = await self._open_checked_socket(
                    self.target.host,
                    self.clock_port,
                    request,
                    stream_limit=max(8192, MAX_HEADER_BYTES + MAX_CLOCK_BODY_BYTES),
                    before_write=mark_sent,
                )
                status, headers = await self._read_http_head(reader)
                if 300 <= status < 400:
                    raise HttpCameraFault("Camera /clock redirects are not allowed", incompatible=True)
                if status != 200:
                    raise HttpCameraFault(
                        f"Camera /clock request failed with status {status}",
                        incompatible=status in (400, 401, 403, 404, 405, 415),
                    )
                media_type, _ = _parse_media_type(headers.get("content-type", ""))
                if media_type != "application/json":
                    raise HttpCameraFault("Unsupported camera /clock Content-Type", incompatible=True)
                if headers.get("x-laf-request") != nonce:
                    raise HttpCameraFault("Camera /clock response does not match its request")
                body_bytes = await self._read_bounded_body(reader, headers, MAX_CLOCK_BODY_BYTES)
                received = self.monotonic()
        except HttpCameraFault:
            self._estimate = None
            raise
        except (OSError, TimeoutError) as exc:
            self._estimate = None
            raise HttpCameraFault("Camera /clock response was unavailable or over budget") from exc
        finally:
            if writer is not None:
                writer.close()
                try:
                    await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
                except (OSError, TimeoutError):
                    pass

        try:
            payload = _parse_clock_json(body_bytes)
            if set(payload) != {"boot_id", "camera_rx_us", "camera_tx_us"}:
                raise HttpCameraFault("Camera /clock JSON fields are invalid", incompatible=True)
            boot_id = payload["boot_id"]
            rx_us = payload["camera_rx_us"]
            tx_us = payload["camera_tx_us"]
            if (
                not isinstance(boot_id, str)
                or HEX_ID.fullmatch(boot_id) is None
                or type(rx_us) is not int
                or type(tx_us) is not int
                or not 0 <= rx_us <= SAFE_INTEGER
                or not 0 <= tx_us <= SAFE_INTEGER
            ):
                raise HttpCameraFault("Camera /clock JSON values are invalid", incompatible=True)
            hdr_boot = headers.get("x-laf-boot-id")
            hdr_rx = _parse_unsigned(headers.get("x-laf-clock-rx-us"), label="clock rx")
            hdr_tx = _parse_unsigned(headers.get("x-laf-clock-tx-us"), label="clock tx")
            if hdr_boot != boot_id or hdr_rx != rx_us or hdr_tx != tx_us:
                raise HttpCameraFault("Camera /clock headers do not match body", incompatible=True)

            received_us = math.ceil(received * 1_000_000)
            rtt = received_us - sent_us
            processing = tx_us - rx_us
            guard = drift_us(rtt)
            low, high = sent_us - rx_us - guard, received_us - tx_us + guard
            if (
                not 0 < rtt <= limit
                or not 0 <= processing <= rtt + guard
                or high < low
                or high - low > self.profile.bound("clock_uncertainty_limit_us")
            ):
                raise HttpCameraFault("Camera clock round trip or uncertainty exceeds its bound")
        except HttpCameraFault:
            self._estimate = None
            raise

        changed = self._boot_id is not None and self._boot_id != boot_id
        if changed:
            self._sequence = 0
            self._last_source_us = -1
            self._needs_epoch_rotation = True
        self._boot_id = boot_id
        self._estimate = ClockEstimate(received_us, rx_us, tx_us, low, high)
        return changed

    def _parse_frame_metadata(self, headers: Mapping[str, str], expected_boot_id: str) -> tuple[int, int]:
        boot = headers.get("x-laf-boot-id")
        if boot is None or HEX_ID.fullmatch(boot) is None:
            raise HttpCameraFault("Missing or invalid camera X-LAF-Boot-Id", incompatible=True)
        if boot != expected_boot_id:
            self._estimate = None
            raise HttpCameraFault("Camera boot epoch changed", epoch_changed=True)
        sequence = _parse_unsigned(headers.get("x-laf-capture-seq"), minimum=1, label="capture sequence")
        source_us = _parse_unsigned(headers.get("x-laf-capture-us"), minimum=0, label="capture timestamp")
        if sequence <= self._sequence or source_us <= self._last_source_us:
            raise HttpCameraFault("Camera acquisition did not advance")
        return sequence, source_us

    async def _read_multipart_frame(self, expected_boot_id: str) -> tuple[int, int, bytes]:
        stream = self._stream_buffer
        boundary = self._stream_boundary
        assert stream is not None and boundary is not None
        delimiter = b"--" + boundary
        buf = stream.buf

        skipped_eol = 0
        while buf and buf[0] in (10, 13):
            del buf[0]
            skipped_eol += 1
            if skipped_eol > MAX_HEADER_BYTES:
                raise HttpCameraFault("Camera MJPEG boundary preamble exceeded bound", incompatible=True)
        if not buf and not await stream.fill():
            raise HttpCameraFault("Camera MJPEG stream closed")

        # Find the part boundary delimiter (allowing leading CRLF/preamble up to MAX_HEADER_BYTES).
        while True:
            idx = buf.find(delimiter)
            if idx != -1:
                if idx > MAX_HEADER_BYTES:
                    raise HttpCameraFault("Camera MJPEG boundary preamble exceeded bound", incompatible=True)
                after = idx + len(delimiter)
                while len(buf) < after + 2:
                    if not await stream.fill():
                        raise HttpCameraFault("Camera MJPEG stream ended at boundary")
                tail = buf[after:after + 2]
                if tail == b"--":
                    raise HttpCameraFault("Camera MJPEG stream ended")
                if tail == b"\r\n":
                    del buf[:after + 2]
                    break
                if tail[:1] == b"\n":
                    del buf[:after + 1]
                    break
                # Allow optional linear whitespace before CRLF after boundary.
                eol = buf.find(b"\n", after)
                while eol == -1:
                    if len(buf) - after > 64:
                        raise HttpCameraFault("Malformed MJPEG boundary line", incompatible=True)
                    if not await stream.fill():
                        raise HttpCameraFault("Camera MJPEG stream ended at boundary")
                    eol = buf.find(b"\n", after)
                trailing = bytes(buf[after:eol]).rstrip(b"\r")
                if not trailing.strip(b" \t"):
                    del buf[:eol + 1]
                    break
                # False match inside preamble; advance past this occurrence.
                del buf[:after]
                continue
            if len(buf) > MAX_HEADER_BYTES + len(delimiter):
                raise HttpCameraFault("Camera MJPEG boundary not found within header bound", incompatible=True)
            if not await stream.fill():
                raise HttpCameraFault("Camera MJPEG stream closed")

        # Read per-part headers bounded by MAX_HEADER_BYTES.
        while (sep := buf.find(b"\r\n\r\n")) == -1:
            if len(buf) >= MAX_HEADER_BYTES:
                raise HttpCameraFault("Camera MJPEG part headers exceed bound")
            if not await stream.fill():
                raise HttpCameraFault("Camera MJPEG stream closed during part headers")
        if sep + 4 > MAX_HEADER_BYTES:
            raise HttpCameraFault("Camera MJPEG part headers exceed bound")
        part_lines = bytes(buf[:sep]).split(b"\r\n")
        del buf[:sep + 4]
        part_headers = _parse_headers(part_lines)
        part_type, _ = _parse_media_type(part_headers.get("content-type", ""))
        if part_type != "image/jpeg":
            raise HttpCameraFault("Unsupported MJPEG part content-type", incompatible=True)
        sequence, source_us = self._parse_frame_metadata(part_headers, expected_boot_id)

        if "content-length" in part_headers:
            size = _parse_content_length(part_headers["content-length"], self.max_jpeg_bytes)
            while len(buf) < size:
                if not await stream.fill():
                    raise HttpCameraFault("Camera MJPEG frame was truncated")
            jpeg = bytes(buf[:size])
            del buf[:size]
            return sequence, source_us, jpeg

        # Bounded boundary scan when Content-Length is omitted.
        crlf_delim = b"\r\n" + delimiter
        lf_delim = b"\n" + delimiter
        scan_from = 0
        while True:
            pos_crlf = buf.find(crlf_delim, scan_from)
            pos_lf = buf.find(lf_delim, scan_from)
            match: tuple[int, int] | None = None
            if pos_crlf != -1 and (pos_lf == -1 or pos_crlf <= pos_lf):
                match = (pos_crlf, 2)
            elif pos_lf != -1:
                match = (pos_lf, 1)
            if match is not None:
                pos, skip = match
                if pos > self.max_jpeg_bytes:
                    raise HttpCameraFault("Camera JPEG exceeds maximum size")
                jpeg = bytes(buf[:pos])
                del buf[:pos + skip]
                return sequence, source_us, jpeg
            scan_from = max(0, len(buf) - len(crlf_delim))
            if len(buf) > self.max_jpeg_bytes + len(crlf_delim):
                raise HttpCameraFault("Camera JPEG exceeds maximum size")
            if not await stream.fill():
                raise HttpCameraFault("Camera MJPEG stream closed before part boundary")

    async def capture(self) -> Capture:
        estimate = self._estimate
        boot_id = self._boot_id
        if estimate is None or boot_id is None:
            raise HttpCameraFault("Camera clock is not synchronized")
        age_limit_ms = self.profile.bound("capture_age_limit_ms")
        timeout = age_limit_ms / 1000

        if self._stream_buffer is None and self._last_capture_at is not None:
            wait = CAPTURE_PACE_SECONDS - (self.monotonic() - self._last_capture_at)
            if wait > 0:
                await asyncio.sleep(wait)

        try:
            async with asyncio.timeout(timeout):
                if self._stream_buffer is not None:
                    sequence, source_us, jpeg = await self._read_multipart_frame(boot_id)
                else:
                    reader, writer = await self._open_socket()
                    self._reader, self._writer = reader, writer
                    status, headers = await self._read_http_head(reader)
                    if 300 <= status < 400:
                        raise HttpCameraFault("Camera HTTP redirects are not allowed", incompatible=True)
                    if status != 200:
                        raise HttpCameraFault(
                            f"Camera HTTP request failed with status {status}",
                            incompatible=status in (400, 401, 403, 404, 405, 415),
                        )
                    media_type, params = _parse_media_type(headers.get("content-type", ""))
                    if media_type == "image/jpeg":
                        sequence, source_us = self._parse_frame_metadata(headers, boot_id)
                        jpeg = await self._read_bounded_body(reader, headers, self.max_jpeg_bytes)
                        await self.close()
                    elif media_type == "multipart/x-mixed-replace":
                        boundary = _normalize_boundary(params.get("boundary", ""))
                        transfer = headers.get("transfer-encoding", "").lower()
                        if transfer and transfer != "chunked":
                            raise HttpCameraFault("Unsupported Transfer-Encoding from camera", incompatible=True)
                        stream = _StreamBuffer(
                            reader,
                            chunked=(transfer == "chunked"),
                            max_chunk_bytes=self.max_jpeg_bytes + MAX_HEADER_BYTES,
                        )
                        self._stream_buffer = stream
                        self._stream_boundary = boundary
                        sequence, source_us, jpeg = await self._read_multipart_frame(boot_id)
                    else:
                        raise HttpCameraFault("Unsupported camera Content-Type", incompatible=True)
        except HttpCameraFault:
            await self.reset()
            raise
        except (OSError, TimeoutError) as exc:
            await self.reset()
            raise HttpCameraFault("Camera stream was unavailable or timed out") from exc

        if len(jpeg) == 0 or len(jpeg) > self.max_jpeg_bytes:
            await self.reset()
            raise HttpCameraFault("Camera JPEG size is invalid")

        try:
            sample = validate_jpeg_header(jpeg, self.profile)
        except ValueError as exc:
            await self.reset()
            raise HttpCameraFault("Camera returned an invalid or oversized JPEG") from exc

        received = self.monotonic()
        try:
            age_ms = estimate.age_ms(source_us, math.ceil(received * 1_000_000), self.profile)
        except CameraFault as exc:
            self._estimate = None
            await self.reset()
            raise HttpCameraFault(str(exc)) from exc
        if self.monotonic() >= self.clock_deadline:
            self._estimate = None
            await self.reset()
            raise HttpCameraFault("Camera clock synchronization expired")

        self._last_capture_at = received
        stream_epoch = self._active_stream_epoch()
        self._sequence = sequence
        self._last_source_us = source_us
        return Capture(
            stream_epoch=stream_epoch,
            clock_epoch=boot_id,
            sequence=sequence,
            source_us=source_us,
            observed_at=received,
            age_ms=age_ms,
            width=sample.width,
            height=sample.height,
            jpeg=sample.jpeg,
            received_at_ms=self.utc(),
        )
