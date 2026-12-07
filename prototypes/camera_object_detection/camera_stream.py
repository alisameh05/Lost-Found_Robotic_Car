"""PROTOTYPE (unqualified Fixture): single-consumer reader for the ESP32-CAM (OV2640) MJPEG stream.

The ESP32-CAM serves ``multipart/x-mixed-replace`` on ``:81/stream`` and allows very few stream
clients, so this server is the only consumer: it keeps only the newest JPEG (no backlog, no lag)
and re-serves it to the browser. Parts with ``Content-Length`` and parts that must be found by
scanning for the next boundary are both supported; chunked transfer encoding is decoded by
``http.client``. The reader runs only while Tab 1 is active and can be stopped and restarted.
"""

from __future__ import annotations

import logging
import socket
import threading
import time
import urllib.request
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from lan import stream_url_for

LOGGER = logging.getLogger(__name__)

SOI = b"\xff\xd8"
EOI = b"\xff\xd9"
MAX_JPEG_BYTES = 512 * 1024
MAX_HEADER_BYTES = 2048
READ_CHUNK = 64 * 1024
CONNECT_TIMEOUT = 2.5  # LAN only; also bounds how long a stop waits on a pending connect
READ_TIMEOUT = 10.0  # weak ESP32 Wi-Fi delivers bursts with multi-second gaps; stop() aborts reads anyway
RECONNECT_MIN = 0.5
RECONNECT_MAX = 5.0
FRESH_SECONDS = 2.0
FPS_WINDOW = 20
JOIN_TIMEOUT = 3.0


def parse_boundary(content_type: str) -> bytes:
    """Extract the multipart boundary from a Content-Type header."""
    for part in content_type.split(";")[1:]:
        key, _, value = part.strip().partition("=")
        if key.lower() == "boundary" and value:
            boundary = value.strip().strip('"')
            while boundary.startswith("--"):
                boundary = boundary[2:]
            if boundary:
                return boundary.encode("ascii", "ignore")
    raise ValueError("Stream response has no multipart boundary.")


class MjpegParser:
    """Incremental multipart/x-mixed-replace parser yielding complete JPEG images."""

    def __init__(self, boundary: bytes, *, max_jpeg_bytes: int = MAX_JPEG_BYTES) -> None:
        self._marker = b"--" + boundary
        self._max_jpeg = max_jpeg_bytes
        self._buf = bytearray()
        self.dropped = 0

    def feed(self, data: bytes) -> list[bytes]:
        self._buf.extend(data)
        frames: list[bytes] = []
        while True:
            start = self._buf.find(self._marker)
            if start < 0:
                keep = len(self._marker) - 1  # a tail that could begin a marker
                if len(self._buf) > keep:
                    del self._buf[:-keep]
                break
            header_end = self._buf.find(b"\r\n\r\n", start)
            if header_end < 0:
                if len(self._buf) - start > MAX_HEADER_BYTES:
                    del self._buf[: start + len(self._marker)]
                    self.dropped += 1
                    continue
                del self._buf[:start]
                break
            length = self._content_length(bytes(self._buf[start:header_end]))
            body_start = header_end + 4
            if length is None:
                nxt = self._buf.find(b"\r\n" + self._marker, body_start)
                if nxt < 0:
                    if len(self._buf) - body_start > self._max_jpeg:
                        del self._buf[:body_start]
                        self.dropped += 1
                        continue
                    del self._buf[:start]
                    break
                body_end, consumed = nxt, nxt
            else:
                if length <= 0 or length > self._max_jpeg:
                    del self._buf[:body_start]
                    self.dropped += 1
                    continue
                if len(self._buf) < body_start + length:
                    del self._buf[:start]
                    break
                body_end = consumed = body_start + length
            body = bytes(self._buf[body_start:body_end])
            del self._buf[:consumed]
            if body.startswith(SOI) and body.endswith(EOI):
                frames.append(body)
            else:
                self.dropped += 1
        return frames

    @staticmethod
    def _content_length(head: bytes) -> int | None:
        for line in head.split(b"\r\n")[1:]:
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length":
                try:
                    return int(value.strip())
                except ValueError:
                    return -1
        return None


@dataclass(frozen=True)
class StreamFrame:
    jpeg: bytes
    seq: int
    at: float


def _abort_response(response: Any) -> None:
    """Unblock a pending read from another thread and drop the camera connection."""
    raw = getattr(getattr(response, "fp", None), "raw", None)  # http.client -> SocketIO
    sock = getattr(raw, "_sock", None)
    if isinstance(sock, socket.socket):
        with suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)
    close = getattr(response, "close", None)
    if callable(close):
        with suppress(Exception):  # best effort
            close()


class CameraStream:
    """Keeps only the newest JPEG from the ESP32-CAM stream; reconnects with bounded backoff."""

    def __init__(
        self,
        url: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
        opener: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        self._clock = clock
        self._open = opener
        self._lock = threading.Lock()
        self._frame: StreamFrame | None = None
        self._seq = 0
        self._arrivals: deque[float] = deque(maxlen=FPS_WINDOW)
        self._connected = False
        self._error: str | None = None
        self._url: str | None = stream_url_for(url) if url else None
        self._generation = 0
        self._stop = threading.Event()
        self._stop.set()
        self._thread: threading.Thread | None = None
        self._response: Any = None
        self.connections = 0

    @property
    def url(self) -> str | None:
        return self._url

    @property
    def running(self) -> bool:
        return not self._stop.is_set()

    def configure(self, raw_url: str) -> str:
        """Validate and switch to a new camera URL; drops the current connection."""
        url = stream_url_for(raw_url)
        with self._lock:
            self._url = url
            self._generation += 1
            self._frame = None
            self._arrivals.clear()
            self._error = None
            response = self._response
        if response is not None:
            _abort_response(response)
        return url

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive() and not self._stop.is_set():
                return
            previous = self._thread
        if previous is not None:
            previous.join(timeout=JOIN_TIMEOUT)
        stop = threading.Event()
        with self._lock:
            self._stop = stop
            self._thread = threading.Thread(target=self._run, args=(stop,), name="esp32-mjpeg", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """Stop reading and close the HTTP connection (frees the ESP32-CAM stream slot)."""
        with self._lock:
            self._stop.set()
            response = self._response
            thread = self._thread
        if response is not None:
            _abort_response(response)
        if thread is not None:
            thread.join(timeout=JOIN_TIMEOUT)
        with self._lock:
            self._connected = False
            self._frame = None
            self._arrivals.clear()

    close = stop

    def latest(self) -> StreamFrame | None:
        with self._lock:
            return self._frame

    def is_fresh(self, max_age: float = FRESH_SECONDS) -> bool:
        with self._lock:
            frame = self._frame
            return frame is not None and 0 <= self._clock() - frame.at < max_age

    def status(self) -> dict[str, object]:
        with self._lock:
            frame = self._frame
            arrivals = list(self._arrivals)
            now = self._clock()
            fresh = frame is not None and now - frame.at < FRESH_SECONDS
            fps = 0.0
            if fresh and len(arrivals) >= 2 and arrivals[-1] > arrivals[0]:
                fps = (len(arrivals) - 1) / (arrivals[-1] - arrivals[0])
            return {
                "url": self._url,
                "running": not self._stop.is_set(),
                "connected": self._connected and fresh,
                "fps": round(fps, 1),
                "frame_age_s": round(now - frame.at, 2) if frame else None,
                "frames": self._seq,
                "error": self._error,
            }

    def _publish(self, jpeg: bytes) -> None:
        now = self._clock()
        with self._lock:
            self._seq += 1
            self._frame = StreamFrame(jpeg, self._seq, now)
            self._arrivals.append(now)

    def _run(self, stop: threading.Event) -> None:
        backoff = RECONNECT_MIN
        while not stop.is_set():
            with self._lock:
                url, generation = self._url, self._generation
            if not url:
                stop.wait(0.25)
                continue
            try:
                self._read_stream(url, generation, stop)
                backoff = RECONNECT_MIN
            except Exception as exc:  # noqa: BLE001 - any network error means reconnect
                if stop.is_set():
                    break
                with self._lock:
                    self._connected = False
                    self._error = f"{type(exc).__name__}: {exc}"
                LOGGER.warning("ESP32-CAM stream unavailable (%s); retrying in %.1fs", exc, backoff)
                stop.wait(backoff)
                backoff = min(RECONNECT_MAX, backoff * 2)

    def _read_stream(self, url: str, generation: int, stop: threading.Event) -> None:
        request = urllib.request.Request(url, headers={"Accept": "multipart/x-mixed-replace"})
        response = self._open(request, timeout=CONNECT_TIMEOUT)
        try:
            with self._lock:
                if stop.is_set() or generation != self._generation:
                    return
                self._response = response
            self.connections += 1
            sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
            if isinstance(sock, socket.socket):
                sock.settimeout(READ_TIMEOUT)
            boundary = parse_boundary(response.headers.get("Content-Type", ""))
            parser = MjpegParser(boundary)
            with self._lock:
                self._connected = True
                self._error = None
            while not stop.is_set():
                with self._lock:
                    if generation != self._generation:
                        return
                chunk = response.read1(READ_CHUNK)
                if not chunk:
                    raise ConnectionError("Camera closed the stream.")
                for jpeg in parser.feed(chunk):
                    self._publish(jpeg)
        finally:
            with self._lock:
                if self._response is response:
                    self._response = None
                self._connected = False
            _abort_response(response)
