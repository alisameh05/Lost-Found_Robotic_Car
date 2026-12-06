"""PROTOTYPE (unqualified Fixture): background reader for the ESP32-CAM MJPEG stream.

The ``esp32_cam_serial_terminal`` firmware serves ``multipart/x-mixed-replace`` on port 81 and
allows few concurrent stream clients, so the server is the only stream consumer and re-serves
frames to the browser itself.
"""

from __future__ import annotations

import logging
import threading
import time
import urllib.request
from collections import deque
from dataclasses import dataclass
from typing import Callable

from lan import stream_url_for

LOGGER = logging.getLogger(__name__)

SOI = b"\xff\xd8"
EOI = b"\xff\xd9"
MAX_JPEG_BYTES = 512 * 1024
MAX_HEADER_BYTES = 2048
READ_CHUNK = 64 * 1024
RECONNECT_MIN = 0.5
RECONNECT_MAX = 5.0
FPS_WINDOW = 20


def parse_boundary(content_type: str) -> bytes:
    """Extract the multipart boundary from a Content-Type header."""
    for part in content_type.split(";")[1:]:
        key, _, value = part.strip().partition("=")
        if key.lower() == "boundary" and value:
            return value.strip().strip('"').lstrip("-").encode("ascii", "ignore")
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
                # Keep only a tail that could hold the beginning of a marker.
                keep = len(self._marker) - 1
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
                        del self._buf[: body_start]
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


class CameraStream:
    """Keeps only the newest JPEG from the camera stream and reconnects with backoff."""

    def __init__(self, url: str | None, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._frame: StreamFrame | None = None
        self._seq = 0
        self._arrivals: deque[float] = deque(maxlen=FPS_WINDOW)
        self._connected = False
        self._error: str | None = None
        self._url: str | None = None
        self._generation = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._response: object | None = None
        if url:
            self._url = stream_url_for(url)

    @property
    def url(self) -> str | None:
        return self._url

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
        self._abort(response)
        return url

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="esp32-mjpeg", daemon=True)
            self._thread.start()

    def close(self) -> None:
        self._stop.set()
        with self._lock:
            response = self._response
        self._abort(response)
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    @staticmethod
    def _abort(response: object | None) -> None:
        close = getattr(response, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001 - best effort to unblock a pending read
                pass

    def latest(self) -> StreamFrame | None:
        with self._lock:
            return self._frame

    def is_fresh(self, max_age: float = 2.0) -> bool:
        """True when a frame arrived within ``max_age`` seconds."""
        with self._lock:
            frame = self._frame
            return frame is not None and 0 <= self._clock() - frame.at < max_age

    def status(self) -> dict[str, object]:
        with self._lock:
            frame = self._frame
            arrivals = list(self._arrivals)
            now = self._clock()
            fps = 0.0
            if len(arrivals) >= 2 and arrivals[-1] > arrivals[0]:
                fps = (len(arrivals) - 1) / (arrivals[-1] - arrivals[0])
            age = round(now - frame.at, 2) if frame else None
            fresh = frame is not None and now - frame.at < 2.0
            return {
                "url": self._url,
                "connected": self._connected and fresh,
                "fps": round(fps, 1) if fresh else 0.0,
                "frame_age_s": age,
                "frames": self._seq,
                "error": self._error,
            }

    def _publish(self, jpeg: bytes) -> None:
        now = self._clock()
        with self._lock:
            self._seq += 1
            self._frame = StreamFrame(jpeg, self._seq, now)
            self._arrivals.append(now)

    def _run(self) -> None:
        backoff = RECONNECT_MIN
        while not self._stop.is_set():
            with self._lock:
                url, generation = self._url, self._generation
            if not url:
                self._stop.wait(0.25)
                continue
            try:
                self._read_stream(url, generation)
                backoff = RECONNECT_MIN
            except Exception as exc:  # noqa: BLE001 - any network error means reconnect
                with self._lock:
                    self._connected = False
                    self._error = f"{type(exc).__name__}: {exc}"
                LOGGER.warning("ESP32 stream unavailable (%s); retrying in %.1fs", exc, backoff)
                self._stop.wait(backoff)
                backoff = min(RECONNECT_MAX, backoff * 2)

    def _read_stream(self, url: str, generation: int) -> None:
        request = urllib.request.Request(url, headers={"Accept": "multipart/x-mixed-replace"})
        with urllib.request.urlopen(request, timeout=5.0) as response:  # noqa: S310 - LAN-validated
            boundary = parse_boundary(response.headers.get("Content-Type", ""))
            parser = MjpegParser(boundary)
            with self._lock:
                self._response = response
                self._connected = True
                self._error = None
            try:
                while not self._stop.is_set():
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
                    self._response = None
                    self._connected = False
