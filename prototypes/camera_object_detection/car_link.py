"""PROTOTYPE (unqualified Fixture): wireless HC-05 BLE car control + HC-SR04 advisory telemetry.

Reuses ``backend.app.ble_terminal_link.ble_terminal_opener`` for Windows BLE GATT
``FFE0/FFE1`` transport without modifying ``backend/``. Sends single-byte ASCII commands
matching ``prototypes/p/p.ino``:

* ``"forward"``  -> ``b"W"``
* ``"backward"`` -> ``b"S"``
* ``"left"``     -> ``b"A"``
* ``"right"``    -> ``b"D"``
* ``"stop"``     -> ``b"X"``

HC-SR04 ultrasonic lines (``D:<mm>mm`` and ``D:ERR(...)``) are strictly advisory and never
auto-stop or block driving. There is no simulated car mode and no deadman/heartbeat timer.
"""

from __future__ import annotations

import logging
import re
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

LOGGER = logging.getLogger(__name__)

DIRECTION_BYTES: dict[str, bytes] = {
    "forward": b"W",
    "backward": b"S",
    "left": b"A",
    "right": b"D",
}
STOP_BYTE = b"X"

PROXIMITY_LINE_LIMIT = 64
PROXIMITY_MAX_MM = 5000
PROXIMITY_STALE_SECONDS = 2.5
RECONNECT_DELAY = 0.75
RECONNECT_MAX_DELAY = 5.0
STABLE_CONNECTION_SECONDS = 5.0
POLL_INTERVAL = 0.05
WRITE_WAIT_TIMEOUT = 2.5
DISCONNECT_WAIT_TIMEOUT = 5.0
TX_LOG_LIMIT = 16

_PROX_MM_RE = re.compile(rb"^D:(\d{1,5})(?:mm)?$")
_PROX_ERR_RE = re.compile(rb"^D:ERR(?:\((HIGH|NORISE|RANGE|TIMEOUT)\))?$")

OpenTransport = Callable[[], AbstractContextManager[Any]]


class CarDisabledError(PermissionError):
    """Raised when connecting while car control is disabled (--no-car)."""


class CarNotConnectedError(OSError):
    """Raised when sending a drive command without an active BLE connection."""


class BoundedLineBuffer:
    """Split newline-delimited BLE notification chunks while dropping oversized noise."""

    def __init__(self, limit: int = PROXIMITY_LINE_LIMIT) -> None:
        self._limit = limit
        self._buffer = bytearray()
        self._discarding = False

    def reset(self) -> None:
        self._buffer.clear()
        self._discarding = False

    def feed(self, chunk: bytes) -> list[bytes]:
        lines: list[bytes] = []
        while chunk:
            newline = chunk.find(b"\n")
            if self._discarding:
                if newline < 0:
                    return lines
                chunk = chunk[newline + 1 :]
                self._discarding = False
                continue
            if newline < 0:
                if len(self._buffer) + len(chunk) > self._limit:
                    self._buffer.clear()
                    self._discarding = True
                else:
                    self._buffer.extend(chunk)
                return lines
            line = bytes(self._buffer) + chunk[:newline]
            self._buffer.clear()
            chunk = chunk[newline + 1 :]
            if len(line) <= self._limit:
                lines.append(line)
        return lines


@dataclass(frozen=True)
class ProximityReading:
    """Parsed HC-SR04 line from the Uno sketch."""

    kind: str  # "distance" | "error"
    distance_mm: int | None
    error: str | None


def parse_ultrasonic_line(line: bytes) -> ProximityReading | None:
    """Parse one ASCII line from ``p.ino``, ignoring command echoes and unknown lines."""
    text = line.strip()
    if not text:
        return None
    if match := _PROX_ERR_RE.fullmatch(text):
        code = match.group(1).decode("ascii") if match.group(1) else "ERR"
        return ProximityReading("error", None, code)
    if match := _PROX_MM_RE.fullmatch(text):
        mm = int(match.group(1))
        if 1 <= mm <= PROXIMITY_MAX_MM:
            return ProximityReading("distance", mm, None)
        return ProximityReading("error", None, "RANGE")
    return None


@dataclass
class _PendingCommand:
    data: bytes
    direction: str | None
    reason: str
    done: threading.Event
    error: Exception | None = None


class CarLink:
    """Thread-safe controller for the HC-05 BLE car link and HC-SR04 telemetry."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        open_transport: OpenTransport | None = None,
        ble_address: str | None = None,
        ble_name: str = "HC-05",
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], datetime] = datetime.now,
        reconnect_delay: float = RECONNECT_DELAY,
        max_reconnect_delay: float = RECONNECT_MAX_DELAY,
        stable_seconds: float = STABLE_CONNECTION_SECONDS,
        stale_seconds: float = PROXIMITY_STALE_SECONDS,
    ) -> None:
        self._enabled = enabled
        self._ble_address = ble_address
        self._ble_name = ble_name
        if open_transport is None and enabled:
            from backend.app.ble_terminal_link import ble_terminal_opener

            open_transport = ble_terminal_opener(ble_address, ble_name)
        self._open_transport = open_transport
        self._clock = clock
        self._wall = wall
        self._reconnect_delay = reconnect_delay
        self._max_reconnect_delay = max(reconnect_delay, max_reconnect_delay)
        self._stable_seconds = stable_seconds
        self._stale_seconds = stale_seconds

        self._cond = threading.Condition()
        self._wake = threading.Event()
        self._closed = threading.Event()
        self._worker: threading.Thread | None = None

        self._want_connected = enabled
        self._reconnect_now = False
        self._in_session = False
        self._connected = False
        self._connected_at = 0.0
        self._active_transport: Any = None
        self._device_address: str | None = ble_address
        self._output: str | None = None
        self._last_error: str | None = None
        self._pending: _PendingCommand | None = None
        self._last_command: dict[str, Any] | None = None
        self._tx_log: deque[dict[str, Any]] = deque(maxlen=TX_LOG_LIMIT)

        self._rx_lines = BoundedLineBuffer()
        self._distance_mm: int | None = None
        self._distance_cm: float | None = None
        self._prox_error: str | None = None
        self._prox_at: float | None = None
        self._prox_samples = 0

    @property
    def enabled(self) -> bool:
        return self._enabled

    def _signal_worker_locked(self) -> None:
        self._wake.set()
        transport = self._active_transport
        wake = getattr(transport, "wake", None)
        if callable(wake):
            with suppress(Exception):
                wake()
        self._cond.notify_all()

    def start(self) -> None:
        if not self._enabled or self._closed.is_set():
            return
        with self._cond:
            if self._worker is not None and self._worker.is_alive():
                return
            self._worker = threading.Thread(target=self._run, daemon=True, name="hc05-car-link")
            self._worker.start()

    def close(self) -> None:
        self._closed.set()
        with self._cond:
            self._want_connected = False
            self._output = None
            if self._pending is not None:
                self._pending.error = CarNotConnectedError("Car link is shutting down.")
                self._pending.done.set()
                self._pending = None
            self._signal_worker_locked()
            worker = self._worker
        if worker is not None and worker.is_alive():
            worker.join(timeout=DISCONNECT_WAIT_TIMEOUT)

    def connect(self) -> dict[str, Any]:
        if not self._enabled:
            raise CarDisabledError("Wireless car BLE control is disabled (--no-car).")
        with self._cond:
            self._want_connected = True
            self._reconnect_now = True
            self._signal_worker_locked()
            return self._status_locked()

    def disconnect(self) -> dict[str, Any]:
        with self._cond:
            if not self._enabled:
                return self._status_locked()
            self._want_connected = False
            self._output = None
            if self._pending is not None:
                self._pending.error = CarNotConnectedError("Disconnected by operator.")
                self._pending.done.set()
                self._pending = None
            self._signal_worker_locked()
            deadline = time.monotonic() + DISCONNECT_WAIT_TIMEOUT
            while self._in_session and time.monotonic() < deadline:
                self._cond.wait(timeout=0.05)
            return self._status_locked()

    def _enqueue_locked(self, data: bytes, direction: str | None, reason: str) -> _PendingCommand:
        cmd = _PendingCommand(
            data=data,
            direction=direction,
            reason=reason,
            done=threading.Event(),
        )
        if self._pending is not None:
            self._pending.done.set()
        self._pending = cmd
        self._signal_worker_locked()
        return cmd

    def drive(self, direction: str, *, reason: str = "OperatorDrive") -> dict[str, Any]:
        if direction not in DIRECTION_BYTES:
            raise ValueError(f"Unsupported car direction: {direction!r}")
        with self._cond:
            if not self._enabled or not self._connected or self._closed.is_set() or not self._want_connected:
                raise CarNotConnectedError("Wireless car HC-05 BLE link is not connected.")
            if self._output == direction and self._pending is None:
                return self._status_locked()
            cmd = self._enqueue_locked(DIRECTION_BYTES[direction], direction, reason)
        if not cmd.done.wait(WRITE_WAIT_TIMEOUT):
            raise CarNotConnectedError("Timed out waiting for BLE write.")
        if cmd.error is not None:
            raise CarNotConnectedError(str(cmd.error)) from cmd.error
        return self.status()

    def stop(self, reason: str = "OperatorStop") -> dict[str, Any]:
        with self._cond:
            self._output = None
            if not self._enabled or not self._connected or self._closed.is_set():
                if self._pending is not None:
                    self._pending.done.set()
                    self._pending = None
                return self._status_locked()
            cmd = self._enqueue_locked(STOP_BYTE, None, reason)
        cmd.done.wait(WRITE_WAIT_TIMEOUT)
        return self.status()

    def status(self) -> dict[str, Any]:
        with self._cond:
            return self._status_locked()

    def _status_locked(self) -> dict[str, Any]:
        if not self._enabled:
            state = "disabled"
        elif self._connected:
            state = "connected"
        elif self._want_connected and not self._closed.is_set():
            state = "connecting"
        else:
            state = "disconnected"

        now = self._clock()
        age_s = round(max(0.0, now - self._prox_at), 2) if self._prox_at is not None else None
        if not self._connected:
            stale = False
        elif age_s is not None:
            stale = age_s > self._stale_seconds
        else:
            stale = (now - self._connected_at) > self._stale_seconds

        return {
            "enabled": self._enabled,
            "state": state,
            "connected": self._connected,
            "device_name": self._ble_name,
            "device_address": self._device_address,
            "output": self._output if self._connected else None,
            "last_command": dict(self._last_command) if self._last_command is not None else None,
            "last_error": self._last_error,
            "proximity": {
                "distance_mm": self._distance_mm,
                "distance_cm": self._distance_cm,
                "error": self._prox_error,
                "age_s": age_s,
                "stale": stale,
                "samples": self._prox_samples,
            },
            "log": list(self._tx_log),
        }

    # --- worker thread -------------------------------------------------------------------------

    def _record_tx_locked(self, data: bytes, direction: str | None, reason: str) -> None:
        entry = {
            "t": self._wall().strftime("%H:%M:%S.%f")[:-3],
            "byte": data.decode("ascii", errors="replace"),
            "direction": direction or "stop",
            "reason": reason,
        }
        self._last_command = entry
        self._tx_log.appendleft(entry)

    def _write_tx(self, transport: Any, data: bytes, direction: str | None, reason: str) -> None:
        transport.write(data)
        with self._cond:
            self._output = direction
            self._last_error = None
            self._record_tx_locked(data, direction, reason)

    def _drain_rx(self, transport: Any) -> None:
        chunk = transport.read()
        if not chunk:
            return
        for line in self._rx_lines.feed(chunk):
            reading = parse_ultrasonic_line(line)
            if reading is None:
                continue
            now = self._clock()
            with self._cond:
                self._prox_at = now
                self._prox_samples += 1
                if reading.kind == "distance" and reading.distance_mm is not None:
                    self._distance_mm = reading.distance_mm
                    self._distance_cm = round(reading.distance_mm / 10.0, 1)
                    self._prox_error = None
                else:
                    self._distance_mm = None
                    self._distance_cm = None
                    self._prox_error = reading.error

    def _serve(self, transport: Any) -> None:
        self._rx_lines.reset()
        resolved_addr = (
            getattr(transport, "address", None)
            or getattr(getattr(transport, "_client", None), "address", None)
        )
        self._write_tx(transport, STOP_BYTE, None, "Connected")
        with self._cond:
            self._active_transport = transport
            self._connected = True
            self._connected_at = self._clock()
            if resolved_addr:
                self._device_address = str(resolved_addr)
            self._last_error = None
            self._cond.notify_all()

        wait_fn = getattr(transport, "wait", None)
        try:
            while not self._closed.is_set():
                with self._cond:
                    if not self._want_connected:
                        break
                    cmd = self._pending
                    self._pending = None
                if not transport.poll():
                    raise OSError("Wireless car HC-05 BLE link disconnected")
                self._drain_rx(transport)
                if cmd is not None:
                    try:
                        self._write_tx(transport, cmd.data, cmd.direction, cmd.reason)
                    except Exception as exc:
                        cmd.error = exc
                        cmd.done.set()
                        raise
                    cmd.done.set()
                    continue
                self._wake.clear()
                with self._cond:
                    if self._closed.is_set() or not self._want_connected or self._pending is not None:
                        continue
                if callable(wait_fn):
                    if not wait_fn(POLL_INTERVAL):
                        raise OSError("Wireless car HC-05 BLE link disconnected")
                else:
                    self._wake.wait(POLL_INTERVAL)
        finally:
            stop_reason = "Shutdown" if self._closed.is_set() else "Disconnect"
            with suppress(OSError, ValueError):
                self._write_tx(transport, STOP_BYTE, None, stop_reason)

    def _clear_session(self, error: str | None = None) -> None:
        self._rx_lines.reset()
        with self._cond:
            self._connected = False
            self._active_transport = None
            self._output = None
            self._distance_mm = None
            self._distance_cm = None
            self._prox_error = None
            self._prox_at = None
            if error is not None:
                self._last_error = error
            if self._pending is not None:
                self._pending.error = CarNotConnectedError(error or "Wireless car BLE link disconnected.")
                self._pending.done.set()
                self._pending = None
            self._cond.notify_all()

    def _run(self) -> None:
        backoff = self._reconnect_delay
        last_logged: str | None = None
        while not self._closed.is_set():
            with self._cond:
                while not self._closed.is_set() and not self._want_connected:
                    self._cond.wait(timeout=0.2)
                if self._closed.is_set():
                    return
                if self._reconnect_now:
                    backoff = self._reconnect_delay
                    self._reconnect_now = False
                self._in_session = True

            started: float | None = None
            error_msg: str | None = None
            try:
                assert self._open_transport is not None
                with self._open_transport() as transport:
                    if self._closed.is_set() or not self._want_connected:
                        continue
                    last_logged = None
                    started = self._clock()
                    self._serve(transport)
            except (OSError, ValueError) as exc:
                if started is not None and self._clock() - started >= self._stable_seconds:
                    backoff = self._reconnect_delay
                error_msg = str(exc)
                log = LOGGER.warning if error_msg != last_logged else LOGGER.debug
                log("HC-05 BLE car link unavailable (%s); retrying in %.2fs", error_msg, backoff)
                last_logged = error_msg
            finally:
                self._clear_session(error_msg)
                with self._cond:
                    self._in_session = False
                    self._cond.notify_all()

            if error_msg is not None and not self._closed.is_set():
                with self._cond:
                    if not self._closed.is_set() and self._want_connected and not self._reconnect_now:
                        self._cond.wait(timeout=backoff)
                backoff = min(self._max_reconnect_delay, backoff * 2)
