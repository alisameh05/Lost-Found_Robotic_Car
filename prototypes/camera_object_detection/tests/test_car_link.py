"""Hardware-free tests for the wireless HC-05 BLE car link and HC-SR04 parser."""

from __future__ import annotations

import threading
import time
from collections import deque
from contextlib import contextmanager

import pytest
from car_link import CarDisabledError, CarLink, CarNotConnectedError


class FakeTransport:
    """In-test fake matching backend.app.ble_terminal_link.TerminalTransport."""

    def __init__(self, *, fail_writes: int = 0, address: str = "AA:BB:CC:DD:EE:FF") -> None:
        self.address = address
        self.writes: list[bytes] = []
        self.rx: deque[bytes] = deque()
        self.alive = True
        self.closed = False
        self.fail_writes = fail_writes
        self._lock = threading.Lock()
        self._wake = threading.Event()

    def push_rx(self, chunk: bytes) -> None:
        with self._lock:
            self.rx.append(chunk)
        self._wake.set()

    def drop(self) -> None:
        self.alive = False
        self._wake.set()

    def wake(self) -> None:
        self._wake.set()

    def poll(self) -> bool:
        return self.alive

    def wait(self, timeout: float) -> bool:
        self._wake.wait(timeout)
        self._wake.clear()
        return self.alive

    def read(self) -> bytes:
        with self._lock:
            if not self.rx:
                return b""
            data = b"".join(self.rx)
            self.rx.clear()
            return data

    def write(self, data: bytes) -> None:
        if not self.alive:
            raise OSError("Fake BLE transport disconnected")
        if self.fail_writes > 0:
            self.fail_writes -= 1
            raise OSError("Fake BLE write failure")
        with self._lock:
            self.writes.append(data)


def wait_until(predicate, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Timed out waiting for condition")


def test_disabled_car_link_reports_disabled_and_allows_safe_stop():
    opened = []

    @contextmanager
    def opener():
        opened.append(1)
        yield FakeTransport()

    car = CarLink(enabled=False, open_transport=opener, ble_name="HC-05")
    car.start()
    try:
        st = car.status()
        assert st["enabled"] is False
        assert st["state"] == "disabled"
        assert st["connected"] is False
        assert opened == []

        with pytest.raises(CarDisabledError):
            car.connect()
        with pytest.raises(CarNotConnectedError):
            car.drive("forward")
        stopped = car.stop("OperatorStop")
        assert stopped["output"] is None
    finally:
        car.close()


def test_connect_writes_stop_drives_wasd_dedupes_and_disconnects_cleanly():
    transports: list[FakeTransport] = []

    @contextmanager
    def opener():
        t = FakeTransport()
        transports.append(t)
        try:
            yield t
        finally:
            t.closed = True

    car = CarLink(enabled=True, open_transport=opener, ble_name="HC-05", reconnect_delay=0.02, max_reconnect_delay=0.05)
    car.start()
    try:
        wait_until(lambda: car.status()["connected"] is True)
        t = transports[-1]
        assert t.writes == [b"X"]
        assert car.status()["device_address"] == "AA:BB:CC:DD:EE:FF"

        car.drive("forward", reason="KeyW")
        car.drive("forward", reason="Repeat")  # deduplicated
        car.drive("left", reason="KeyA")
        car.drive("backward", reason="KeyS")
        car.drive("right", reason="KeyD")
        assert t.writes == [b"X", b"W", b"A", b"S", b"D"]
        assert car.status()["output"] == "right"

        # No periodic heartbeat / deadman timer fires while holding a direction.
        time.sleep(0.15)
        assert t.writes == [b"X", b"W", b"A", b"S", b"D"]

        car.stop("KeyUp")
        assert t.writes == [b"X", b"W", b"A", b"S", b"D", b"X"]
        assert car.status()["output"] is None

        # Manual disconnect sends X, closes transport, and stays disconnected until connect().
        car.disconnect()
        wait_until(lambda: car.status()["state"] == "disconnected")
        assert t.closed is True
        assert t.writes[-1] == b"X"
        time.sleep(0.08)
        assert len(transports) == 1

        with pytest.raises(CarNotConnectedError):
            car.drive("forward")

        car.connect()
        wait_until(lambda: car.status()["connected"] is True)
        assert len(transports) == 2
        assert transports[-1].writes == [b"X"]
    finally:
        car.close()
        wait_until(lambda: transports[-1].closed is True)
        assert transports[-1].writes[-1] == b"X"


def test_ultrasonic_parser_handles_chunked_mm_errors_echoes_and_staleness():
    now = [10.0]

    def fake_clock() -> float:
        return now[0]

    transport = FakeTransport()

    @contextmanager
    def opener():
        yield transport

    car = CarLink(enabled=True, open_transport=opener, clock=fake_clock, reconnect_delay=0.02, max_reconnect_delay=0.05)
    car.start()
    try:
        wait_until(lambda: car.status()["connected"] is True)
        assert car.status()["proximity"]["stale"] is False

        # Chunked D:<mm>mm over \r\n
        transport.push_rx(b"D:18")
        time.sleep(0.03)
        assert car.status()["proximity"]["distance_mm"] is None

        transport.push_rx(b"4mm\r\n")
        wait_until(lambda: car.status()["proximity"]["distance_mm"] == 184)
        prox = car.status()["proximity"]
        assert prox["distance_cm"] == 18.4
        assert prox["error"] is None
        assert prox["samples"] == 1
        assert prox["stale"] is False

        # Command echoes & oversized noise must not clobber valid ultrasonic reading
        transport.push_rx(b"W\r\nREADY\r\n" + b"Z" * 80 + b"\r\nX\r\n")
        time.sleep(0.05)
        prox = car.status()["proximity"]
        assert prox["distance_mm"] == 184
        assert prox["distance_cm"] == 18.4
        assert prox["samples"] == 1

        # Strictly advisory: close range (<20cm) does not stop or block driving
        car.drive("forward", reason="KeyW")
        assert car.status()["output"] == "forward"

        # Errors clear distance and record error code, still never stopping motors
        for code in ("HIGH", "NORISE", "RANGE", "TIMEOUT"):
            transport.push_rx(f"D:ERR({code})\r\n".encode("ascii"))
            wait_until(lambda c=code: car.status()["proximity"]["error"] == c)
            prox = car.status()["proximity"]
            assert prox["distance_mm"] is None
            assert prox["distance_cm"] is None
        assert car.status()["output"] == "forward"
        car.drive("left", reason="KeyA")
        assert transport.writes[-1] == b"A"

        # Bare D:ERR and bare D:<mm> tolerance
        transport.push_rx(b"D:ERR\n")
        wait_until(lambda: car.status()["proximity"]["error"] == "ERR")
        transport.push_rx(b"D:1230\r\n")
        wait_until(lambda: car.status()["proximity"]["distance_mm"] == 1230)
        assert car.status()["proximity"]["distance_cm"] == 123.0

        # Staleness when > 2.5s passes without a new reading; still allows driving
        now[0] = 13.0
        prox = car.status()["proximity"]
        assert prox["age_s"] == 3.0
        assert prox["stale"] is True
        car.drive("backward", reason="KeyS")
        assert car.status()["output"] == "backward"
    finally:
        car.close()


def test_auto_connect_backoff_recovers_and_tx_log_caps_at_16():
    attempts = 0
    transport = FakeTransport()

    @contextmanager
    def flaky_opener():
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise OSError("HC-05 powered off")
        yield transport

    car = CarLink(
        enabled=True,
        open_transport=flaky_opener,
        reconnect_delay=0.02,
        max_reconnect_delay=0.04,
    )
    car.start()
    try:
        # start() returns immediately while connecting in background
        assert car.status()["state"] in ("connecting", "connected")
        wait_until(lambda: car.status()["connected"] is True)
        assert attempts == 3
        assert car.status()["last_error"] is None

        # Invalid direction raises ValueError
        with pytest.raises(ValueError):
            car.drive("spin")

        # Send > 16 commands and verify TX log keeps latest 16 entries with expected shape
        directions = ["forward", "left", "backward", "right"]
        for i in range(20):
            car.drive(directions[i % 4], reason=f"step-{i}")
        st = car.status()
        assert len(st["log"]) == 16
        assert st["log"][0]["reason"] == "step-19"
        assert st["log"][0]["byte"] == "D"
        assert st["log"][0]["direction"] == "right"
        assert "t" in st["log"][0]
        assert st["last_command"] == st["log"][0]
    finally:
        car.close()


def test_write_failure_disconnects_and_surfaces_error():
    drive_fail_transport = FakeTransport()

    @contextmanager
    def fail_on_drive_opener():
        yield drive_fail_transport

    car = CarLink(enabled=True, open_transport=fail_on_drive_opener, reconnect_delay=0.02, max_reconnect_delay=0.04)
    car.start()
    try:
        wait_until(lambda: car.status()["connected"] is True)
        drive_fail_transport.fail_writes = 1
        with pytest.raises(CarNotConnectedError):
            car.drive("forward")
        assert car.status()["output"] is None
    finally:
        car.close()

