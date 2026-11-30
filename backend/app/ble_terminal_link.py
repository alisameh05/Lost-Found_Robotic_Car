"""Direct Serial Bluetooth Terminal (ASCII F/B/L/R/S) adapter over Windows BLE GATT FFE0/FFE1."""

import asyncio
import re
import sys
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from importlib import import_module
from threading import Event, Lock, Thread
from time import monotonic
from typing import TYPE_CHECKING, Any, Protocol

from .ble_link import (
    CHARACTERISTIC,
    CONNECT_TIMEOUT,
    DISCONNECT_TIMEOUT,
    NOTIFY_TIMEOUT,
    SERVICE,
    close_throughput_request,
    request_throughput_optimized,
)
from .motion import COMMAND_FAILURES, Direction
from .simulation import ProximitySample

if TYPE_CHECKING:
    from bleak import BleakClient
    from bleak.backends.characteristic import BleakGATTCharacteristic

DIRECTION_BYTES: dict[Direction, bytes] = {
    "forward": b"F",
    "backward": b"B",
    "left": b"L",
    "right": b"R",
}
STOP_BYTE = b"S"
WRITE_TIMEOUT = 1.0
RECONNECT_DELAY = 0.5
POLL_INTERVAL = 0.05
RX_BUFFER_LIMIT = 1024
PROXIMITY_LINE_LIMIT = 64
PROXIMITY_MAX_DISTANCE_MM = 6000

_MAC_COLON = re.compile(r"(?:^|[-_\\])([0-9a-f]{2}(?:[:-][0-9a-f]{2}){5})(?:$|\\)", re.IGNORECASE)
_MAC_PLAIN = re.compile(r"(?:^|DEV_)([0-9a-f]{12})(?:$|\\)", re.IGNORECASE)
_PROX_VALUE = re.compile(rb"^D:(\d{1,4})$")
_PROX_ERR = re.compile(rb"^D:ERR$")


def parse_proximity_line(line: bytes) -> tuple[bool, int | None]:
    """Parse one ASCII BLE proximity line, returning (recognized, distance_mm)."""
    text = line.strip()
    if not text:
        return (False, None)
    if _PROX_ERR.fullmatch(text):
        return (True, None)
    if match := _PROX_VALUE.fullmatch(text):
        value = int(match.group(1))
        return (True, value if 1 <= value <= PROXIMITY_MAX_DISTANCE_MM else None)
    return (False, None)


class _BoundedLineBuffer:
    """Split newline-delimited chunks while dropping oversized unterminated noise."""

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
                chunk = chunk[newline + 1:]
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
            chunk = chunk[newline + 1:]
            if len(line) <= self._limit:
                lines.append(line)
        return lines


def normalize_ble_address(raw: str) -> str | None:
    text = raw.strip()
    if match := _MAC_COLON.search(text):
        digits = re.sub(r"[:-]", "", match.group(1)).upper()
    elif match := _MAC_PLAIN.search(text):
        digits = match.group(1).upper()
    else:
        return None
    return ":".join(digits[index:index + 2] for index in range(0, 12, 2))


async def resolve_ble_address(address: str | None, name: str) -> str | None:
    if address is not None:
        return normalize_ble_address(address)
    target = name.strip().casefold()
    if sys.platform == "win32":
        with suppress(Exception):
            bluetooth = import_module("winrt.windows.devices.bluetooth")
            enumeration = import_module("winrt.windows.devices.enumeration")

            selector = bluetooth.BluetoothLEDevice.get_device_selector_from_pairing_state(True)
            devices = await enumeration.DeviceInformation.find_all_async_aqs_filter(selector)
            for info in devices:
                if (info.name or "").strip().casefold() == target:
                    if resolved := normalize_ble_address(str(info.id)):
                        return resolved
    with suppress(Exception):
        from bleak import BleakScanner

        discovered = await BleakScanner.discover(timeout=4.0)
        for device in discovered:
            if (device.name or "").strip().casefold() == target:
                if resolved := normalize_ble_address(device.address):
                    return resolved
    return None


class TerminalTransport(Protocol):
    def write(self, data: bytes) -> None: ...
    def poll(self) -> bool: ...
    def read(self) -> bytes: ...


OpenTerminalTransport = Callable[[], AbstractContextManager[TerminalTransport]]


class BleTerminalTransport:
    def __init__(self, runner: asyncio.Runner, client: "BleakClient", write_timeout: float = WRITE_TIMEOUT):
        self._runner = runner
        self._client = client
        self._write_timeout = write_timeout
        self._characteristic: BleakGATTCharacteristic | None = None
        self._use_response = True
        self._rx_lock = Lock()
        self._received: deque[int] = deque(maxlen=RX_BUFFER_LIMIT)

    async def connect(self) -> None:
        await asyncio.wait_for(self._client.connect(), CONNECT_TIMEOUT)
        service = self._client.services.get_service(SERVICE)
        endpoint = service.get_characteristic(CHARACTERISTIC) if service else None
        props = set(endpoint.properties) if endpoint is not None else set()
        if endpoint is None or not ({"write", "write-without-response"} & props):
            raise OSError("The BLE device does not expose a writable FFE0/FFE1 serial characteristic")
        self._use_response = "write" in props
        if "notify" in props:
            await asyncio.wait_for(self._client.start_notify(endpoint, self._notification), NOTIFY_TIMEOUT)
        self._characteristic = endpoint

    def _notification(self, _: "BleakGATTCharacteristic", chunk: bytearray) -> None:
        with self._rx_lock:
            self._received.extend(chunk)

    def read(self) -> bytes:
        with self._rx_lock:
            if not self._received:
                return b""
            data = bytes(self._received)
            self._received.clear()
            return data

    def poll(self) -> bool:
        self._runner.run(asyncio.sleep(0))
        return bool(self._client.is_connected)

    def write(self, data: bytes) -> None:
        self._runner.run(self._write(data))

    async def _write(self, data: bytes) -> None:
        from bleak.exc import BleakError

        endpoint = self._characteristic
        if endpoint is None or not self._client.is_connected:
            raise OSError("The BLE serial terminal link is disconnected")
        try:
            async with asyncio.timeout(self._write_timeout):
                await self._client.write_gatt_char(endpoint, data, response=self._use_response)
        except BleakError as error:
            raise OSError("The BLE serial terminal write failed") from error


@contextmanager
def open_ble_terminal(
    address: str | None, name: str = "HC-05", *, write_timeout: float = WRITE_TIMEOUT,
) -> Iterator[BleTerminalTransport]:
    if sys.platform != "win32":
        raise OSError("The Windows BLE serial terminal transport requires Windows")
    try:
        from bleak import BleakClient
        from bleak.backends.device import BLEDevice
        from bleak.exc import BleakError
    except ImportError as error:
        raise OSError("The Windows BLE runtime is unavailable") from error

    with asyncio.Runner() as runner:
        resolved = runner.run(resolve_ble_address(address, name))
        if resolved is None:
            raise OSError(f"BLE serial terminal device '{address or name}' was not found")
        device = BLEDevice(resolved, None, None)
        client: BleakClient | None = None
        throughput_handle: Any = None
        transport: BleTerminalTransport | None = None
        try:
            for cached, services in ((True, [SERVICE]), (False, None)):
                candidate = BleakClient(
                    device,
                    services=services,
                    winrt={"address_type": "public", "use_cached_services": cached},
                )
                attempt = BleTerminalTransport(runner, candidate, write_timeout)
                try:
                    runner.run(attempt.connect())
                    client = candidate
                    transport = attempt
                    throughput_handle = request_throughput_optimized(client)
                    break
                except (BleakError, OSError):
                    with suppress(OSError, BleakError):
                        runner.run(asyncio.wait_for(candidate.disconnect(), DISCONNECT_TIMEOUT))
                    if not cached:
                        raise
            assert transport is not None
            yield transport
        except BleakError as error:
            raise OSError("The BLE serial terminal link is unavailable") from error
        finally:
            close_throughput_request(throughput_handle)
            if client is not None:
                with suppress(OSError, BleakError):
                    runner.run(asyncio.wait_for(client.disconnect(), DISCONNECT_TIMEOUT))


class BleTerminalCommandLink:
    """LiveCommandSink sending single-byte ASCII F/B/L/R/S commands over BLE GATT FFE0/FFE1."""

    def __init__(
        self,
        open_transport: OpenTerminalTransport,
        *,
        clock: Callable[[], float] = monotonic,
        renew_interval: float = 0.15,
    ):
        self._open = open_transport
        self._clock = clock
        self._renew_interval = renew_interval
        self._lock = Lock()
        self._wake = Event()
        self._closed = Event()
        self._worker = Thread(target=self._run, daemon=True, name="hc05-ble-terminal")
        self._connected = False
        self._active = False
        self._stop_requested = False
        self._pending: Direction | None = None
        self._output: Direction | None = None
        self._next_write = 0.0
        self._latched_fault: str | None = None
        self._proximity_lock = Lock()
        self._proximity: deque[ProximitySample | None] = deque(maxlen=8)
        self._proximity_epoch = 0
        self._proximity_sequence = 0
        self._source_epoch = ""
        self._rx_lines = _BoundedLineBuffer()

    def start(self) -> None:
        self._worker.start()

    def close(self) -> None:
        self._closed.set()
        self._wake.set()
        if self._worker.is_alive():
            self._worker.join()

    @property
    def cause(self) -> str | None:
        with self._lock:
            if not self._connected or self._latched_fault or self._closed.is_set():
                return "NOT_READY"
            return None

    @property
    def output(self) -> Direction | None:
        with self._lock:
            if not self._connected or self._latched_fault or self._closed.is_set():
                return None
            return self._output

    @property
    def failure(self) -> str:
        with self._lock:
            return self._latched_fault or "CommandUnavailable"

    @property
    def latched_failure(self) -> str | None:
        with self._lock:
            return self._latched_fault

    def probe(self) -> bool:
        return self.cause is None

    def pulse(self, generation: int, direction: Direction, deadline: float) -> str | None:
        del generation
        with self._lock:
            now = self._clock()
            if not self._connected or self._latched_fault or self._closed.is_set():
                return self._latched_fault or "CommandUnavailable"
            if now >= deadline:
                return None
            self._active = True
            if self._pending != direction and (self._output != direction or now >= self._next_write):
                self._pending = direction
                self._wake.set()
        return None

    def revoke(self, generation: int, cause: str) -> None:
        del generation
        with self._lock:
            if cause in COMMAND_FAILURES:
                self._latched_fault = None
            self._stop_requested |= self._active or self._output is not None
            self._active = False
            self._pending = None
            self._output = None
            self._next_write = 0.0
            self._wake.set()

    def _note_proximity(self, sample: ProximitySample | None) -> None:
        with self._proximity_lock:
            if len(self._proximity) == self._proximity.maxlen:
                self._proximity.clear()
                self._proximity.append(None)
            self._proximity.append(sample)

    def take_proximity(self) -> tuple[ProximitySample | None, ...]:
        with self._proximity_lock:
            samples = tuple(self._proximity)
            self._proximity.clear()
            return samples

    def _drain_proximity(self, transport: TerminalTransport) -> None:
        for line in self._rx_lines.feed(transport.read()):
            recognized, distance_mm = parse_proximity_line(line)
            if recognized:
                self._proximity_sequence += 1
                self._note_proximity(
                    ProximitySample(self._source_epoch, self._proximity_sequence, self._clock(), distance_mm),
                )

    def _disconnect(self) -> None:
        self._rx_lines.reset()
        self._note_proximity(None)
        with self._lock:
            if self._active or self._output is not None:
                self._latched_fault = "CommandUnavailable"
            self._connected = False
            self._active = False
            self._stop_requested = False
            self._pending = None
            self._output = None
            self._next_write = 0.0

    def _serve(self, transport: TerminalTransport) -> None:
        self._rx_lines.reset()
        self._proximity_epoch += 1
        self._source_epoch = f"ble-terminal-{self._proximity_epoch}"
        self._proximity_sequence = 0
        transport.write(STOP_BYTE)
        with self._lock:
            self._connected = True
            self._output = None
            self._stop_requested = False
        while not self._closed.is_set():
            if not transport.poll():
                raise OSError("The BLE serial terminal link disconnected")
            self._drain_proximity(transport)
            with self._lock:
                stop = self._stop_requested
                if stop:
                    self._stop_requested = False
                    direction = None
                else:
                    direction = self._pending
                    self._pending = None
            if stop:
                transport.write(STOP_BYTE)
                with self._lock:
                    self._output = None
                    self._next_write = 0.0
                continue
            if direction is not None:
                transport.write(DIRECTION_BYTES[direction])
                with self._lock:
                    if not self._stop_requested and self._active:
                        self._output = direction
                        self._next_write = self._clock() + self._renew_interval
                continue
            self._wake.wait(POLL_INTERVAL)
            self._wake.clear()

    def _run(self) -> None:
        while not self._closed.is_set():
            try:
                with self._open() as transport:
                    if self._closed.is_set():
                        return
                    try:
                        self._serve(transport)
                    finally:
                        with suppress(OSError, ValueError):
                            transport.write(STOP_BYTE)
            except (OSError, ValueError):
                self._disconnect()
                self._closed.wait(RECONNECT_DELAY)
            else:
                self._disconnect()
