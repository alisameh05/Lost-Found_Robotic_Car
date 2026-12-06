"""Direct Serial Bluetooth Terminal (ASCII F/B/L/R/S) adapter over Windows BLE GATT FFE0/FFE1."""

import argparse
import asyncio
import logging
import re
import sys
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass
from importlib import import_module
from threading import Event, Lock, Thread
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal, Protocol

from .ble_link import (
    CHARACTERISTIC,
    CONNECT_TIMEOUT,
    DISCONNECT_TIMEOUT,
    NOTIFY_TIMEOUT,
    SERVICE,
)
from .motion import COMMAND_FAILURES, Direction
from .simulation import ProximitySample

if TYPE_CHECKING:
    from bleak import BleakClient
    from bleak.backends.characteristic import BleakGATTCharacteristic

LOGGER = logging.getLogger(__name__)

DIRECTION_BYTES: dict[Direction, bytes] = {
    "forward": b"F",
    "backward": b"B",
    "left": b"L",
    "right": b"R",
}
STOP_BYTE = b"S"
WRITE_TIMEOUT = 1.0
RECONNECT_DELAY = 0.75
RECONNECT_MAX_DELAY = 5.0
STABLE_CONNECTION_SECONDS = 5.0
KEEPALIVE_INTERVAL = 3.0
CACHE_INVALIDATE_FAILURES = 2
POLL_INTERVAL = 0.05
RX_BUFFER_LIMIT = 1024
PROXIMITY_LINE_LIMIT = 64
PROXIMITY_MAX_DISTANCE_MM = 6000
PROXIMITY_SILENCE_SECONDS = 3.0
DIAGNOSE_SECONDS = 10.0

BleAddressType = Literal["public", "random"] | None


@dataclass(frozen=True)
class BleTarget:
    address: str
    address_type: BleAddressType = "public"

_MAC_COLON = re.compile(r"(?:^|[-_\\])([0-9a-f]{2}(?:[:-][0-9a-f]{2}){5})(?:$|\\)", re.IGNORECASE)
_MAC_PLAIN = re.compile(r"(?:^|DEV_)([0-9a-f]{12})(?:$|\\)", re.IGNORECASE)
_PROX_VALUE = re.compile(rb"^D:(\d{1,4})$")
_PROX_ERR = re.compile(rb"^D:ERR$")


ProximityLineKind = Literal["valid", "error", "out_of_range", "other"]


def classify_proximity_line(
    line: bytes, advisory_max_mm: int = PROXIMITY_MAX_DISTANCE_MM,
) -> tuple[ProximityLineKind, int | None]:
    """Classify one RX line for diagnostics: a valid reading, D:ERR, an out-of-range D:<mm>, or other bytes."""
    text = line.strip()
    if _PROX_ERR.fullmatch(text):
        return ("error", None)
    if match := _PROX_VALUE.fullmatch(text):
        value = int(match.group(1))
        return ("valid" if 1 <= value <= advisory_max_mm else "out_of_range", value)
    return ("other", None)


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


def _discovered_address_type(device: Any) -> BleAddressType:
    details = getattr(device, "details", None)
    args = getattr(details, "adv", None) or getattr(details, "scan", None)
    kind = getattr(args, "bluetooth_address_type", None)
    name = getattr(kind, "name", "")
    if name == "PUBLIC":
        return "public"
    if name == "RANDOM":
        return "random"
    return None


async def resolve_ble_target(
    address: str | None, name: str, *, address_type: BleAddressType = "public",
) -> BleTarget | None:
    if address is not None:
        normalized = normalize_ble_address(address)
        return BleTarget(normalized, address_type) if normalized is not None else None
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
                        return BleTarget(resolved, "public")
    with suppress(Exception):
        from bleak import BleakScanner

        discovered = await BleakScanner.discover(timeout=4.0)
        for device in discovered:
            if (device.name or "").strip().casefold() == target:
                if resolved := normalize_ble_address(device.address):
                    return BleTarget(resolved, _discovered_address_type(device))
    return None


async def resolve_ble_address(address: str | None, name: str) -> str | None:
    target = await resolve_ble_target(address, name)
    return target.address if target is not None else None


class ProximityRxDiagnostics:
    """Edge-triggered proximity telemetry diagnostics: log each state change once, never every sample."""

    def __init__(
        self,
        advisory_max_mm: int = PROXIMITY_MAX_DISTANCE_MM,
        *,
        silence_seconds: float = PROXIMITY_SILENCE_SECONDS,
        logger: logging.Logger = LOGGER,
    ) -> None:
        self._advisory_max_mm = advisory_max_mm
        self._silence_seconds = silence_seconds
        self._logger = logger
        self.state: str | None = None
        self._rx_bytes = 0
        self._quiet_since = 0.0

    def connected(self, now: float) -> None:
        self.state = None
        self._rx_bytes = 0
        self._quiet_since = now

    def raw(self, count: int) -> None:
        self._rx_bytes += count

    def line(self, line: bytes, now: float) -> None:
        kind, value = classify_proximity_line(line, self._advisory_max_mm)
        if kind == "other":
            return  # Command echoes and noise neither prove nor disprove proximity telemetry.
        self._quiet_since = now
        if kind == self.state:
            return
        self.state = kind
        if kind == "valid":
            self._logger.info("HC-05 BLE proximity telemetry: valid HC-SR04 reading received (%d mm)", value)
        elif kind == "error":
            self._logger.warning(
                "HC-05 BLE proximity telemetry: D:ERR received (no echo, unplugged sensor, or Echo stuck HIGH)",
            )
        else:
            self._logger.warning(
                "HC-05 BLE proximity telemetry: reading %d mm is outside the advisory range 1..%d mm",
                value, self._advisory_max_mm,
            )

    def tick(self, now: float) -> None:
        if self.state == "silent" or now - self._quiet_since < self._silence_seconds:
            return
        self.state = "silent"
        if self._rx_bytes == 0:
            self._logger.warning(
                "HC-05 BLE proximity telemetry: no BLE RX bytes for %.1fs; check the FFE1 notify/indicate "
                "subscription and that the Uno serial-terminal firmware is running", self._silence_seconds,
            )
        else:
            self._logger.warning(
                "HC-05 BLE proximity telemetry: no D:<mm> or D:ERR lines for %.1fs (%d RX bytes received); "
                "readings are stale", self._silence_seconds, self._rx_bytes,
            )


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
        self._disconnected = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._async_wake: asyncio.Event | None = None
        self._rx_lock = Lock()
        self._received: deque[int] = deque(maxlen=RX_BUFFER_LIMIT)
        self.properties: frozenset[str] = frozenset()
        self.subscribed = False

    def handle_disconnect(self, _client: Any = None) -> None:
        self._disconnected = True
        self.wake()
        LOGGER.warning("HC-05 BLE terminal link disconnected by OS/peripheral")

    def wake(self) -> None:
        loop, wake = self._loop, self._async_wake
        if loop is not None and wake is not None and not loop.is_closed():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(wake.set)

    async def connect(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._async_wake = asyncio.Event()
        await asyncio.wait_for(self._client.connect(), CONNECT_TIMEOUT)
        service = self._client.services.get_service(SERVICE)
        endpoint = service.get_characteristic(CHARACTERISTIC) if service else None
        props = set(endpoint.properties) if endpoint is not None else set()
        if endpoint is None or not ({"write", "write-without-response"} & props):
            raise OSError("The BLE device does not expose a writable FFE0/FFE1 serial characteristic")
        # Prefer write-without-response when supported to avoid ATT write-response stalls
        # while HC-SR04 proximity notifications stream over half-duplex UART.
        self._use_response = "write-without-response" not in props
        self.properties = frozenset(props)
        LOGGER.info("HC-05 BLE FFE1 characteristic properties: %s", ", ".join(sorted(props)))
        # Bleak subscribes with notifications when offered and falls back to indications otherwise.
        if {"notify", "indicate"} & props:
            await asyncio.wait_for(self._client.start_notify(endpoint, self._notification), NOTIFY_TIMEOUT)
            self.subscribed = True
        else:
            LOGGER.warning(
                "HC-05 BLE FFE1 supports neither notify nor indicate; proximity telemetry cannot be received",
            )
        self._characteristic = endpoint

    def _notification(self, _: "BleakGATTCharacteristic", chunk: bytearray) -> None:
        with self._rx_lock:
            self._received.extend(chunk)
        if self._async_wake is not None:
            self._async_wake.set()

    def read(self) -> bytes:
        with self._rx_lock:
            if not self._received:
                return b""
            data = bytes(self._received)
            self._received.clear()
            return data

    def poll(self) -> bool:
        self._runner.run(asyncio.sleep(0))
        return (not self._disconnected) and bool(self._client.is_connected)

    def wait(self, timeout: float) -> bool:
        return self._runner.run(self._wait_async(timeout))

    async def _wait_async(self, timeout: float) -> bool:
        if self._disconnected or not self._client.is_connected:
            return False
        wake = self._async_wake
        if wake is None:
            await asyncio.sleep(min(timeout, POLL_INTERVAL))
        else:
            try:
                await asyncio.wait_for(wake.wait(), timeout)
            except TimeoutError:
                pass
            wake.clear()
        return (not self._disconnected) and bool(self._client.is_connected)

    def write(self, data: bytes) -> None:
        self._runner.run(self._write(data))

    async def _write(self, data: bytes) -> None:
        from bleak.exc import BleakError

        endpoint = self._characteristic
        if endpoint is None or self._disconnected or not self._client.is_connected:
            raise OSError("The BLE serial terminal link is disconnected")
        try:
            async with asyncio.timeout(self._write_timeout):
                await self._client.write_gatt_char(endpoint, data, response=self._use_response)
        except BleakError as error:
            raise OSError("The BLE serial terminal write failed") from error


@contextmanager
def open_ble_terminal(
    address: str | None,
    name: str = "HC-05",
    *,
    write_timeout: float = WRITE_TIMEOUT,
    address_type: BleAddressType = "public",
) -> Iterator[BleTerminalTransport]:
    if sys.platform != "win32":
        raise OSError("The Windows BLE serial terminal transport requires Windows")
    try:
        from bleak import BleakClient
        from bleak.args.winrt import WinRTClientArgs
        from bleak.backends.device import BLEDevice
        from bleak.exc import BleakError
    except ImportError as error:
        raise OSError("The Windows BLE runtime is unavailable") from error

    with asyncio.Runner() as runner:
        resolved = runner.run(resolve_ble_target(address, name, address_type=address_type))
        if resolved is None:
            raise OSError(f"BLE serial terminal device '{address or name}' was not found")
        device = BLEDevice(resolved.address, None, None)
        client: BleakClient | None = None
        transport: BleTerminalTransport | None = None
        attempts: tuple[tuple[bool, list[str] | None], ...] = (
            (True, [SERVICE]),
            (False, [SERVICE]),
            (False, None),
        )
        try:
            last_error: Exception | None = None
            for cached, services in attempts:
                transport_ref: list[BleTerminalTransport] = []

                def on_disconnect(disconnected_client: Any, ref: list[BleTerminalTransport] = transport_ref) -> None:
                    if ref:
                        ref[0].handle_disconnect(disconnected_client)

                winrt_args: WinRTClientArgs = (
                    {"address_type": resolved.address_type, "use_cached_services": cached}
                    if resolved.address_type is not None
                    else {"use_cached_services": cached}
                )
                candidate = BleakClient(
                    device,
                    services=services,
                    disconnected_callback=on_disconnect,
                    winrt=winrt_args,
                )
                attempt_transport = BleTerminalTransport(runner, candidate, write_timeout)
                transport_ref.append(attempt_transport)
                try:
                    runner.run(attempt_transport.connect())
                    client = candidate
                    transport = attempt_transport
                    LOGGER.info(
                        "Connected HC-05 BLE terminal %s (cached=%s, targeted=%s, write_response=%s)",
                        resolved.address, cached, services is not None, attempt_transport._use_response,
                    )
                    break
                except (BleakError, OSError) as error:
                    last_error = error
                    LOGGER.warning(
                        "HC-05 BLE connect attempt failed for %s (cached=%s, targeted=%s): %s",
                        resolved.address, cached, services is not None, error,
                    )
                    with suppress(OSError, BleakError):
                        runner.run(asyncio.wait_for(candidate.disconnect(), DISCONNECT_TIMEOUT))
            if client is None or transport is None:
                raise OSError("The BLE serial terminal link is unavailable") from last_error
            yield transport
        finally:
            if client is not None:
                with suppress(OSError, BleakError):
                    runner.run(asyncio.wait_for(client.disconnect(), DISCONNECT_TIMEOUT))


def ble_terminal_opener(
    address: str | None,
    name: str = "HC-05",
    *,
    write_timeout: float = WRITE_TIMEOUT,
) -> OpenTerminalTransport:
    """Return an opener that caches the resolved BLE target across transient reconnects."""
    cached: BleTarget | None = None
    consecutive_failures = 0

    @contextmanager
    def open_cached() -> Iterator[TerminalTransport]:
        nonlocal cached, consecutive_failures
        target = cached
        if target is None:
            with asyncio.Runner() as runner:
                target = runner.run(resolve_ble_target(address, name))
            if target is None:
                raise OSError(f"BLE serial terminal device '{address or name}' was not found")
            cached = target
        try:
            with open_ble_terminal(
                target.address,
                name,
                write_timeout=write_timeout,
                address_type=target.address_type,
            ) as transport:
                consecutive_failures = 0
                yield transport
        except (OSError, ValueError):
            consecutive_failures += 1
            if address is None and consecutive_failures >= CACHE_INVALIDATE_FAILURES:
                LOGGER.info(
                    "Clearing cached HC-05 BLE address %s after %d consecutive failures",
                    target.address, consecutive_failures,
                )
                cached = None
                consecutive_failures = 0
            raise

    return open_cached


class BleTerminalCommandLink:
    """LiveCommandSink sending single-byte ASCII F/B/L/R/S commands over BLE GATT FFE0/FFE1."""

    def __init__(
        self,
        open_transport: OpenTerminalTransport,
        *,
        clock: Callable[[], float] = monotonic,
        renew_interval: float = 0.15,
        keepalive_interval: float = KEEPALIVE_INTERVAL,
        reconnect_delay: float = RECONNECT_DELAY,
        max_reconnect_delay: float = RECONNECT_MAX_DELAY,
        stable_seconds: float = STABLE_CONNECTION_SECONDS,
        advisory_max_mm: int = PROXIMITY_MAX_DISTANCE_MM,
        proximity_silence_seconds: float = PROXIMITY_SILENCE_SECONDS,
    ):
        self._open = open_transport
        self._clock = clock
        self._renew_interval = renew_interval
        self._keepalive_interval = keepalive_interval
        self._reconnect_delay = reconnect_delay
        self._max_reconnect_delay = max(reconnect_delay, max_reconnect_delay)
        self._stable_seconds = stable_seconds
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
        self._active_transport: TerminalTransport | None = None
        self._proximity_lock = Lock()
        self._proximity: deque[ProximitySample | None] = deque(maxlen=8)
        self._proximity_epoch = 0
        self._proximity_sequence = 0
        self._source_epoch = ""
        self._rx_lines = _BoundedLineBuffer()
        self._rx_diagnostics = ProximityRxDiagnostics(advisory_max_mm, silence_seconds=proximity_silence_seconds)

    def _signal_worker(self) -> None:
        self._wake.set()
        transport = self._active_transport
        wake = getattr(transport, "wake", None)
        if callable(wake):
            wake()

    def start(self) -> None:
        self._worker.start()

    def close(self) -> None:
        self._closed.set()
        with self._lock:
            self._signal_worker()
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
                self._signal_worker()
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
            self._signal_worker()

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
        data = transport.read()
        self._rx_diagnostics.raw(len(data))
        for line in self._rx_lines.feed(data):
            self._rx_diagnostics.line(line, self._clock())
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
            self._active_transport = None

    def _serve(self, transport: TerminalTransport) -> None:
        self._rx_lines.reset()
        self._proximity_epoch += 1
        self._source_epoch = f"ble-terminal-{self._proximity_epoch}"
        self._proximity_sequence = 0
        transport.write(STOP_BYTE)
        now = self._clock()
        self._rx_diagnostics.connected(now)
        next_keepalive = now + self._keepalive_interval
        with self._lock:
            self._active_transport = transport
            self._connected = True
            self._output = None
            self._stop_requested = False
        wait_fn = getattr(transport, "wait", None)
        while not self._closed.is_set():
            if not transport.poll():
                raise OSError("The BLE serial terminal link disconnected")
            self._drain_proximity(transport)
            self._rx_diagnostics.tick(self._clock())
            self._wake.clear()
            with self._lock:
                stop = self._stop_requested
                if stop:
                    self._stop_requested = False
                    direction = None
                else:
                    direction = self._pending
                    self._pending = None
                idle = not self._active and self._output is None
            if stop:
                transport.write(STOP_BYTE)
                next_keepalive = self._clock() + self._keepalive_interval
                with self._lock:
                    self._output = None
                    self._next_write = 0.0
                continue
            if direction is not None:
                transport.write(DIRECTION_BYTES[direction])
                written_at = self._clock()
                next_keepalive = written_at + self._keepalive_interval
                with self._lock:
                    if not self._stop_requested and self._active:
                        self._output = direction
                        self._next_write = written_at + self._renew_interval
                continue
            now = self._clock()
            if idle and self._keepalive_interval > 0 and now >= next_keepalive:
                transport.write(STOP_BYTE)
                next_keepalive = self._clock() + self._keepalive_interval
                continue
            if self._wake.is_set():
                continue
            wait_time = POLL_INTERVAL
            if idle and self._keepalive_interval > 0:
                wait_time = min(wait_time, max(0.005, next_keepalive - now))
            if callable(wait_fn):
                if not wait_fn(wait_time):
                    raise OSError("The BLE serial terminal link disconnected")
            else:
                self._wake.wait(wait_time)

    def _run(self) -> None:
        backoff = self._reconnect_delay
        last_error: str | None = None
        while not self._closed.is_set():
            started: float | None = None
            try:
                with self._open() as transport:
                    if self._closed.is_set():
                        return
                    last_error = None
                    started = self._clock()
                    try:
                        self._serve(transport)
                    finally:
                        with self._lock:
                            self._active_transport = None
                        with suppress(OSError, ValueError):
                            transport.write(STOP_BYTE)
            except (OSError, ValueError) as error:
                if started is not None and self._clock() - started >= self._stable_seconds:
                    backoff = self._reconnect_delay
                detail = str(error)
                log = LOGGER.warning if detail != last_error else LOGGER.debug
                log("HC-05 BLE terminal link unavailable (%s); retrying in %.2fs", detail, backoff)
                last_error = detail
                self._disconnect()
                self._closed.wait(backoff)
                backoff = min(self._max_reconnect_delay, backoff * 2)
            else:
                self._disconnect()


def diagnose_proximity(
    address: str | None,
    name: str = "HC-05",
    *,
    seconds: float = DIAGNOSE_SECONDS,
    advisory_max_mm: int = PROXIMITY_MAX_DISTANCE_MM,
    out: Callable[[str], None] = print,
    clock: Callable[[], float] = monotonic,
) -> int:
    """Read-only bench probe: connect, print FFE1 properties and raw/parsed proximity lines; never writes."""
    counts: dict[str, int] = {"valid": 0, "error": 0, "out_of_range": 0, "other": 0}
    rx_bytes = 0
    lines = _BoundedLineBuffer()
    with open_ble_terminal(address, name) as transport:
        out(f"FFE1 properties: {', '.join(sorted(transport.properties)) or '<none>'}")
        out(f"Subscribed to notify/indicate: {transport.subscribed}")
        started = clock()
        while (elapsed := clock() - started) < seconds:
            if not transport.wait(min(0.25, max(0.0, seconds - elapsed))):
                out("BLE link disconnected")
                break
            data = transport.read()
            rx_bytes += len(data)
            for line in lines.feed(data):
                kind, value = classify_proximity_line(line, advisory_max_mm)
                counts[kind] += 1
                parsed = f"{value} mm" if value is not None else "-"
                out(f"{clock() - started:7.2f}s raw={line!r} kind={kind} value={parsed}")
    out(
        f"Summary: {rx_bytes} RX bytes, {counts['valid']} valid, {counts['error']} D:ERR, "
        f"{counts['out_of_range']} out of range (1..{advisory_max_mm} mm), {counts['other']} other lines",
    )
    if rx_bytes == 0:
        out("No RX bytes: check FFE1 notify/indicate support, HC-05 pairing, and the Uno serial-terminal firmware.")
    elif counts["valid"] == 0:
        out("No valid readings: check HC-SR04 wiring (Trig D12, Echo D13, 5 V, GND).")
    return 0 if counts["valid"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m backend.app.ble_terminal_link",
        description="Read-only HC-05 BLE proximity telemetry probe. Sends no motor commands.",
    )
    parser.add_argument("--diagnose-proximity", action="store_true", help="listen for proximity lines (default)")
    parser.add_argument("--address", default=None, help="HC-05 BLE address (default: resolve by name)")
    parser.add_argument("--name", default="HC-05", help="paired BLE device name (default: HC-05)")
    parser.add_argument("--seconds", type=float, default=DIAGNOSE_SECONDS, help="listen duration")
    parser.add_argument("--max-mm", type=int, default=4000, help="advisory maximum distance in mm")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        return diagnose_proximity(args.address, args.name, seconds=args.seconds, advisory_max_mm=args.max_mm)
    except OSError as error:
        print(f"BLE link unavailable: {error}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
