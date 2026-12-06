import asyncio
import json
import logging
import socket
import sys
from contextlib import contextmanager, nullcontext
from functools import partial
from io import BytesIO
from pathlib import Path
from secrets import token_hex
from threading import Event, Lock, Thread
from time import monotonic, perf_counter, sleep
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend.app import ble_terminal_link, realtime
from backend.app.ble_link import CHARACTERISTIC, SERVICE
from backend.app.ble_terminal_link import (
    CACHE_INVALIDATE_FAILURES,
    DIRECTION_BYTES,
    STOP_BYTE,
    BleTarget,
    BleTerminalCommandLink,
    BleTerminalTransport,
    ProximityRxDiagnostics,
    ble_terminal_opener,
    classify_proximity_line,
    normalize_ble_address,
    open_ble_terminal,
    parse_proximity_line,
)
from backend.app.config import Config
from backend.app.controller import Controller
from backend.app.gestures import Pose
from backend.app.main import create_app
from backend.app.simulation import (
    BLE_TERMINAL_CAMERA_PROFILE_NAME,
    BLE_TERMINAL_PROFILE_NAME,
    FIXTURES,
    ProximityAdvisory,
    ProximitySample,
    QualificationProfile,
    load_simulation,
)
from backend.tests.device_documents import device_documents, write_device_documents
from backend.tests.test_controller import SERIAL, bt_device, device, fresh_reports
from backend.tests.test_realtime import acquire_body, auth, heartbeat, validate, wait_for
from backend.tests.test_records import BASE, ORIGIN, wait_for_health
from backend.tests.test_registration import submit
from backend.tests.vision_stub import controlled_worker

API = "/api/v1"


class FakeTerminalTransport:
    def __init__(self) -> None:
        self.writes: list[bytes] = []
        self.connected = True
        self.wrote = Event()
        self._rx = bytearray()

    def write(self, data: bytes) -> None:
        if not self.connected:
            raise OSError("Disconnected")
        self.writes.append(data)
        self.wrote.set()

    def poll(self) -> bool:
        return self.connected

    def push_rx(self, data: bytes) -> None:
        self._rx.extend(data)

    def read(self) -> bytes:
        if not self._rx:
            return b""
        data = bytes(self._rx)
        self._rx.clear()
        return data


def wait_until(predicate, timeout: float = 2.0) -> None:
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if predicate():
            return
        Event().wait(0.01)
    assert predicate()


@pytest.mark.parametrize("raw, expected", [
    ("c6:1f:72:b5:76:ea", "C6:1F:72:B5:76:EA"),
    ("C6-1F-72-B5-76-EA", "C6:1F:72:B5:76:EA"),
    ("c61f72b576ea", "C6:1F:72:B5:76:EA"),
    (r"BTHLE\DEV_C61F72B576EA\7&115F2FE1&0&C61F72B576EA", "C6:1F:72:B5:76:EA"),
    ("BluetoothLE#BluetoothLEb8:1e:a4:6d:7b:ec-c6:1f:72:b5:76:ea", "C6:1F:72:B5:76:EA"),
    ("not-a-ble-address", None),
])
def test_normalize_ble_address(raw: str, expected: str | None) -> None:
    assert normalize_ble_address(raw) == expected


@pytest.mark.parametrize("line, expected", [
    (b"D:1", (True, 1)),
    (b"D:245", (True, 245)),
    (b"D:6000", (True, 6000)),
    (b"D:150\r", (True, 150)),
    (b"  D:300 \r", (True, 300)),
    (b"D:0", (True, None)),
    (b"D:6001", (True, None)),
    (b"D:ERR", (True, None)),
    (b"D:ERR\r", (True, None)),
    (b"F", (False, None)),
    (b"B", (False, None)),
    (b"L", (False, None)),
    (b"R", (False, None)),
    (b"S", (False, None)),
    (b"FFFF", (False, None)),
    (b"", (False, None)),
    (b"   \r", (False, None)),
    (b"D:12345", (False, None)),
    (b"D:abc", (False, None)),
    (b"\xff\xfe", (False, None)),
])
def test_parse_proximity_line(line: bytes, expected: tuple[bool, int | None]) -> None:
    assert parse_proximity_line(line) == expected


def test_ble_terminal_transport_writes_ascii_reads_notifications_and_detects_disconnect() -> None:
    bleak = pytest.importorskip("bleak.exc")
    client = Mock(connect=AsyncMock(), start_notify=AsyncMock(), write_gatt_char=AsyncMock())
    characteristic = client.services.get_service.return_value.get_characteristic.return_value
    characteristic.properties = ["write", "notify"]
    client.is_connected = True

    with asyncio.Runner() as runner:
        transport = BleTerminalTransport(runner, client, 0.2)
        runner.run(transport.connect())
        client.services.get_service.assert_called_once_with(SERVICE)
        client.services.get_service.return_value.get_characteristic.assert_called_once_with(CHARACTERISTIC)
        assert transport.poll() is True
        assert transport.read() == b""

        transport._notification(characteristic, bytearray(b"F\nD:15"))
        transport._notification(characteristic, bytearray(b"0\n"))
        assert transport.read() == b"F\nD:150\n"
        assert transport.read() == b""

        transport.write(b"F")
        client.write_gatt_char.assert_awaited_once_with(characteristic, b"F", response=True)

        client.write_gatt_char.side_effect = bleak.BleakError("Dropped")
        with pytest.raises(OSError):
            transport.write(b"S")


def test_ble_terminal_transport_prefers_write_without_response_and_handles_disconnect_callback() -> None:
    pytest.importorskip("bleak")
    client = Mock(connect=AsyncMock(), start_notify=AsyncMock(), write_gatt_char=AsyncMock())
    characteristic = client.services.get_service.return_value.get_characteristic.return_value
    characteristic.properties = ["read", "write", "write-without-response", "notify"]
    client.is_connected = True

    with asyncio.Runner() as runner:
        transport = BleTerminalTransport(runner, client, 0.2)
        runner.run(transport.connect())
        transport.write(b"F")
        client.write_gatt_char.assert_awaited_once_with(characteristic, b"F", response=False)

        assert transport.wait(0.01) is True
        transport._notification(characteristic, bytearray(b"D:250\n"))
        assert transport.read() == b"D:250\n"

        transport.handle_disconnect(client)
        assert transport.poll() is False
        assert transport.wait(0.05) is False
        with pytest.raises(OSError):
            transport.write(b"S")


def test_open_ble_terminal_cached_fallback_cleans_up_partial_connect_and_skips_throughput(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bleak_mod = pytest.importorskip("bleak")
    bleak_exc = pytest.importorskip("bleak.exc")
    monkeypatch.setattr(sys, "platform", "win32")

    calls: list[dict[str, object]] = []
    created_clients: list[Mock] = []

    def fake_client(device, *, services=None, disconnected_callback=None, winrt=None):
        attempt = len(calls)
        calls.append({
            "address": device.address,
            "services": services,
            "disconnected_callback": disconnected_callback,
            "winrt": winrt,
        })
        client = Mock(
            connect=AsyncMock(),
            disconnect=AsyncMock(),
            start_notify=AsyncMock(),
            write_gatt_char=AsyncMock(),
        )
        characteristic = client.services.get_service.return_value.get_characteristic.return_value
        characteristic.properties = ["write", "write-without-response", "notify"]
        client.is_connected = True
        requester = Mock()
        client._backend = Mock(_requester=requester)
        if attempt == 0:
            # Partial connect failure after connect() succeeds must still disconnect candidate.
            client.start_notify.side_effect = bleak_exc.BleakError("CCCD write failed")
        created_clients.append(client)
        return client

    monkeypatch.setattr(bleak_mod, "BleakClient", fake_client)

    with open_ble_terminal("C6:1F:72:B5:76:EA") as transport:
        assert transport.poll() is True
        assert len(calls) == 2
        assert calls[0]["services"] == [SERVICE]
        assert calls[0]["winrt"] == {"use_cached_services": True, "address_type": "public"}
        assert calls[1]["services"] == [SERVICE]
        assert calls[1]["winrt"] == {"use_cached_services": False, "address_type": "public"}
        assert callable(calls[1]["disconnected_callback"])
        # First candidate must have been disconnected after partial failure.
        created_clients[0].disconnect.assert_awaited_once()
        # Throughput-optimized parameter override must not be forced in ble_terminal mode.
        created_clients[1]._backend._requester.request_preferred_connection_parameters.assert_not_called()

    created_clients[1].disconnect.assert_awaited_once()


def test_ble_terminal_opener_caches_resolved_target_and_invalidates_after_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve_calls = 0
    open_calls: list[tuple[str | None, str | None]] = []
    should_fail = False

    async def fake_resolve(_address: str | None, _name: str) -> BleTarget:
        nonlocal resolve_calls
        resolve_calls += 1
        return BleTarget("C6:1F:72:B5:76:EA", "public")

    @contextmanager
    def fake_open(address: str | None, _name: str = "HC-05", *, write_timeout: float = 1.0, address_type=None):
        del write_timeout
        open_calls.append((address, address_type))
        if should_fail:
            raise OSError("Transient disconnect")
        yield FakeTerminalTransport()

    monkeypatch.setattr(ble_terminal_link, "resolve_ble_target", fake_resolve)
    monkeypatch.setattr(ble_terminal_link, "open_ble_terminal", fake_open)

    opener = ble_terminal_opener(None, "HC-05")
    with opener():
        pass
    with opener():
        pass
    assert resolve_calls == 1
    assert open_calls == [("C6:1F:72:B5:76:EA", "public"), ("C6:1F:72:B5:76:EA", "public")]

    should_fail = True
    for _ in range(CACHE_INVALIDATE_FAILURES):
        with pytest.raises(OSError):
            with opener():
                pass
    assert resolve_calls == 1

    should_fail = False
    with opener():
        pass
    assert resolve_calls == 2


def test_ble_terminal_link_sends_idle_keepalive_suppresses_during_drive_and_resets_backoff() -> None:
    now = 100.0
    transport = FakeTerminalTransport()
    open_times: list[float] = []
    allow_connect = True

    @contextmanager
    def open_transport():
        open_times.append(monotonic())
        if not allow_connect or not transport.connected:
            raise OSError("Unavailable")
        yield transport

    link = BleTerminalCommandLink(
        open_transport,
        clock=lambda: now,
        renew_interval=0.05,
        keepalive_interval=0.1,
        reconnect_delay=0.05,
        max_reconnect_delay=0.4,
        stable_seconds=5.0,
    )
    link.start()
    try:
        wait_until(lambda: link.probe() and transport.writes == [STOP_BYTE])

        # Idle keepalive sends periodic STOP_BYTE without affecting readiness.
        now += 0.12
        wait_until(lambda: len(transport.writes) >= 2 and transport.writes[-1] == STOP_BYTE)
        assert link.probe() is True

        # Active drive suppresses idle STOP_BYTE keepalive even past keepalive_interval.
        assert link.pulse(1, "forward", now + 10.0) is None
        wait_until(lambda: link.output == "forward" and transport.writes[-1] == DIRECTION_BYTES["forward"])
        before_drive_wait = len(transport.writes)
        now += 0.25
        sleep(0.08)
        assert all(write != STOP_BYTE for write in transport.writes[before_drive_wait:])

        # Stable connection drop resets reconnect backoff back to reconnect_delay.
        now += 6.0
        transport.connected = False
        wait_until(lambda: not link.probe())
        link.revoke(1, "CommandUnavailable")
        transport.connected = True
        wait_until(lambda: link.probe())
    finally:
        link.close()


def test_ble_terminal_link_sends_stop_directions_revoke_and_handles_disconnect() -> None:
    transport = FakeTerminalTransport()

    @contextmanager
    def open_transport():
        if not transport.connected:
            raise OSError("Unavailable")
        yield transport

    link = BleTerminalCommandLink(open_transport, renew_interval=0.02)
    link.start()
    try:
        wait_until(lambda: link.probe() and transport.writes == [STOP_BYTE])
        for direction, expected in DIRECTION_BYTES.items():
            before = len(transport.writes)
            assert link.pulse(1, direction, monotonic() + 1.0) is None
            wait_until(lambda: len(transport.writes) > before and link.output == direction)
            assert transport.writes[-1] == expected

        before = len(transport.writes)
        link.revoke(1, "InputReleased")
        wait_until(lambda: len(transport.writes) > before and transport.writes[-1] == STOP_BYTE)
        assert link.output is None

        assert link.pulse(2, "forward", monotonic() + 1.0) is None
        wait_until(lambda: link.output == "forward")
        transport.connected = False
        wait_until(lambda: not link.probe() and link.latched_failure == "CommandUnavailable")
        assert link.output is None

        link.revoke(2, "CommandUnavailable")
        assert link.latched_failure is None
        transport.connected = True
        wait_until(lambda: link.probe())
    finally:
        link.close()
    assert transport.writes[-1] == STOP_BYTE


def test_ble_terminal_link_parses_proximity_chunks_and_emits_none_on_disconnect() -> None:
    transport = FakeTerminalTransport()
    now = 10.0

    @contextmanager
    def open_transport():
        if not transport.connected:
            raise OSError("Unavailable")
        yield transport

    link = BleTerminalCommandLink(open_transport, clock=lambda: now, renew_interval=0.02)
    collected = []
    link.start()
    try:
        wait_until(lambda: link.probe() and transport.writes == [STOP_BYTE])
        # Split BLE chunks, ignored command echoes, oversized unterminated noise, and D:ERR.
        transport.push_rx(b"F\nD:15")
        Event().wait(0.08)
        assert link.take_proximity() == ()

        transport.push_rx(b"0\nB\n" + b"X" * 80 + b"more_noise\nD:ERR\nD:350\r\n")
        wait_until(lambda: (collected.extend(link.take_proximity()) or len(collected) >= 3))
        assert [(sample.sequence, sample.distance_mm) for sample in collected if sample is not None] == [
            (1, 150),
            (2, None),
            (3, 350),
        ]
        first_epoch = collected[0].source_epoch
        assert all(sample.source_epoch == first_epoch for sample in collected if sample is not None)

        # Disconnect resets partial buffer and enqueues None.
        transport.push_rx(b"D:2")
        Event().wait(0.08)
        transport.connected = False
        collected.clear()
        wait_until(lambda: (collected.extend(link.take_proximity()) or None in collected))
        assert collected == [None]

        # Reconnect starts a new source_epoch and sequence=1, without leaking pre-disconnect partial bytes.
        collected.clear()
        transport.connected = True
        wait_until(lambda: link.probe())
        transport.push_rx(b"D:400\n")
        wait_until(lambda: (collected.extend(link.take_proximity()) or len(collected) >= 1))
        assert len(collected) == 1 and collected[0] is not None
        assert collected[0].source_epoch != first_epoch
        assert collected[0].sequence == 1
        assert collected[0].distance_mm == 400
    finally:
        link.close()


def component(view: dict, name: str) -> dict:
    return next(row for row in view["readiness"]["components"] if row["component"] == name)


@contextmanager
def authorized_client(config: Config, **app_kwargs: object):
    with TestClient(create_app(config, **app_kwargs), base_url=BASE) as client:
        boot = client.get(API + "/bootstrap", headers=ORIGIN).json()
        headers = auth(boot)
        wait_for_health(client, headers)
        yield client, boot, headers


def test_ble_terminal_app_exposes_profile_and_live_command_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("backend.app.webcam.directshow_devices", lambda: [])
    transport = FakeTerminalTransport()

    @contextmanager
    def open_transport():
        if not transport.connected:
            raise OSError("Unavailable")
        yield transport

    config = Config(tmp_path, backend_mode="ble_terminal")
    with TestClient(create_app(config, ble_terminal_transport=open_transport), base_url=BASE) as client:
        boot = client.get(API + "/bootstrap", headers=ORIGIN).json()
        assert boot["qualification_profile"]["profile_id"] == "ble-terminal-v1"
        assert boot["qualification_profile"]["evidence_kind"] == "Fixture"
        headers = auth(boot)
        wait_for_health(client, headers)

        health = wait_for(client, "/health", headers, lambda data: component(data, "Command")["status"] == "Ready")
        snapshot = client.get(API + "/snapshot", headers=headers).json()
        validate("Health", health)
        validate("Snapshot", snapshot)
        assert component(health, "QualificationProfile")["status"] == "Ready"
        assert component(health, "Command")["status"] == "Ready"
        assert component(health, "RobotVideo")["status"] == "Ready"
        assert transport.writes[0] == STOP_BYTE

        transport.connected = False
        dropped = wait_for(client, "/health", headers, lambda data: component(data, "Command")["status"] == "Unavailable")
        assert component(dropped, "Command")["cause_codes"] == ["NOT_READY"]


def test_ble_terminal_auto_selects_webcam_and_fails_closed_when_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = FakeTerminalTransport()

    @contextmanager
    def open_transport():
        yield transport

    out = BytesIO()
    Image.new("RGB", (640, 480)).save(out, "JPEG")
    jpeg = out.getvalue()
    opened_paths: list[str | None] = []

    @contextmanager
    def fake_open_camera(device_path: str | None):
        opened_paths.append(device_path)
        if not device_path:
            raise OSError("No camera selected")

        def read() -> object:
            sleep(0.02)
            return object()

        yield read

    @contextmanager
    def fake_open_recognizer(_assets: Path | None):
        yield lambda _bgr: Pose("No hand detected")

    monkeypatch.setattr(
        "backend.app.webcam.directshow_devices",
        lambda: [(0, "Integrated Camera", r"\\?\usb#integrated")],
    )
    monkeypatch.setattr("backend.app.main.open_windows_camera", fake_open_camera)
    monkeypatch.setattr("backend.app.main.open_hand_landmarker", fake_open_recognizer)
    monkeypatch.setattr("backend.app.main.encode_preview", lambda _bgr, _label, _limit: jpeg)

    ready_root = tmp_path / "ready"
    ready_root.mkdir()
    with authorized_client(
        Config(ready_root, backend_mode="ble_terminal"), ble_terminal_transport=open_transport,
    ) as (client, _boot, headers):
        health = wait_for(client, "/health", headers, lambda data: component(data, "Webcam")["status"] == "Ready")
        snapshot = wait_for(client, "/snapshot", headers, lambda data: component(data, "Webcam")["status"] == "Ready")
        validate("Health", health)
        validate("Snapshot", snapshot)
        assert component(health, "Webcam")["status"] == "Ready"
        assert component(snapshot, "Webcam")["status"] == "Ready"
        assert opened_paths and opened_paths[0] == r"\\?\usb#integrated"

    monkeypatch.setattr("backend.app.webcam.directshow_devices", lambda: [])
    missing_root = tmp_path / "missing"
    missing_root.mkdir()
    with authorized_client(
        Config(missing_root, backend_mode="ble_terminal"), ble_terminal_transport=open_transport,
    ) as (client, _boot, headers):
        health = client.get(API + "/health", headers=headers).json()
        snapshot = client.get(API + "/snapshot", headers=headers).json()
        assert component(health, "Webcam")["status"] == "Unavailable"
        assert component(health, "Webcam")["cause_codes"] == ["NOT_READY"]
        assert component(snapshot, "Webcam")["status"] == "Unavailable"
        assert component(snapshot, "Webcam")["cause_codes"] == ["NOT_READY"]

    monkeypatch.setattr(
        "backend.app.webcam.directshow_devices",
        lambda: [(0, "Integrated Camera", r"\\?\usb#integrated"), (1, "USB Camera", r"\\?\usb#external")],
    )
    opened_paths.clear()
    override_root = tmp_path / "override"
    override_root.mkdir()
    with authorized_client(
        Config(override_root, backend_mode="ble_terminal", webcam_device_path=r"\\?\usb#external"),
        ble_terminal_transport=open_transport,
    ) as (client, _boot, headers):
        health = wait_for(client, "/health", headers, lambda data: component(data, "Webcam")["status"] == "Ready")
        assert component(health, "Webcam")["status"] == "Ready"
        assert opened_paths and opened_paths[0] == r"\\?\usb#external"


def test_device_mode_without_configured_webcam_never_auto_selects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile, interfaces, evidence, artifact = device_documents()
    interfaces["webcam"] = None
    write_device_documents(tmp_path, profile, interfaces, evidence, artifact)

    enumerated = False

    def fail_if_called() -> list[tuple[int, str, str]]:
        nonlocal enumerated
        enumerated = True
        return [(0, "Integrated Camera", r"\\?\usb#integrated")]

    monkeypatch.setattr("backend.app.webcam.directshow_devices", fail_if_called)

    with authorized_client(Config(tmp_path, backend_mode="device")) as (client, _boot, headers):
        health = client.get(API + "/health", headers=headers).json()
        snapshot = client.get(API + "/snapshot", headers=headers).json()
        assert component(health, "Webcam")["status"] == "Unavailable"
        assert component(health, "Webcam")["cause_codes"] == ["NOT_READY"]
        assert component(snapshot, "Webcam")["status"] == "Unavailable"
        assert component(snapshot, "Webcam")["cause_codes"] == ["NOT_READY"]
        assert enumerated is False


def test_ble_terminal_auto_selects_controller_and_fails_closed_on_zero_or_multiple(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = FakeTerminalTransport()

    @contextmanager
    def open_transport():
        yield transport

    monkeypatch.setattr("backend.app.webcam.directshow_devices", lambda: [])
    calls: list[tuple[str | None, bool]] = []
    devices: list = []

    @contextmanager
    def fake_open_controller(selected_serial: str | None = None, *, allow_bluetooth: bool = False):
        calls.append((selected_serial, allow_bluetooth))
        yield lambda: fresh_reports(devices)

    monkeypatch.setattr("backend.app.main.open_windows_controller", fake_open_controller)

    # 1. Single Bluetooth controller with controller_serial=None -> auto-selects and becomes Ready.
    devices[:] = [bt_device(1, serial=SERIAL)]
    auto_root = tmp_path / "auto"
    auto_root.mkdir()
    with authorized_client(
        Config(auto_root, backend_mode="ble_terminal"), ble_terminal_transport=open_transport,
    ) as (client, _boot, headers):
        health = wait_for(client, "/health", headers, lambda data: component(data, "Controller")["status"] == "Ready")
        snapshot = wait_for(client, "/snapshot", headers, lambda data: component(data, "Controller")["status"] == "Ready")
        assert component(health, "Controller")["status"] == "Ready"
        assert component(snapshot, "Controller")["status"] == "Ready"
        assert calls and calls[0] == (None, True)

        # Two valid controllers -> fails closed (Unavailable / NOT_READY).
        devices.append(device(2, serial="01-23-45-67-89-ab"))
        dropped = wait_for(
            client, "/health", headers, lambda data: component(data, "Controller")["status"] == "Unavailable",
        )
        assert component(dropped, "Controller")["cause_codes"] == ["NOT_READY"]

    # 2. Zero controllers -> stays Unavailable.
    calls.clear()
    devices[:] = []
    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    with authorized_client(
        Config(empty_root, backend_mode="ble_terminal"), ble_terminal_transport=open_transport,
    ) as (client, _boot, headers):
        sleep(0.08)
        health = client.get(API + "/health", headers=headers).json()
        snapshot = client.get(API + "/snapshot", headers=headers).json()
        assert component(health, "Controller")["status"] == "Unavailable"
        assert component(health, "Controller")["cause_codes"] == ["NOT_READY"]
        assert component(snapshot, "Controller")["status"] == "Unavailable"
        assert calls and calls[0] == (None, True)

    # 3. Explicit controller_serial override selects only that serial even with 2 controllers present.
    calls.clear()
    devices[:] = [device(1, serial=SERIAL), bt_device(2, serial="01-23-45-67-89-ab")]
    override_root = tmp_path / "override_ctrl"
    override_root.mkdir()
    with authorized_client(
        Config(override_root, backend_mode="ble_terminal", controller_serial=SERIAL),
        ble_terminal_transport=open_transport,
    ) as (client, _boot, headers):
        health = wait_for(client, "/health", headers, lambda data: component(data, "Controller")["status"] == "Ready")
        assert component(health, "Controller")["status"] == "Ready"
        assert calls and calls[0] == (SERIAL, True)


def test_device_mode_without_configured_controller_never_auto_selects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile, interfaces, evidence, artifact = device_documents()
    interfaces["controller"] = None
    write_device_documents(tmp_path, profile, interfaces, evidence, artifact)

    opened = False

    @contextmanager
    def fail_if_called(selected_serial: str | None = None, *, allow_bluetooth: bool = False):
        nonlocal opened
        opened = True
        yield lambda: ()

    monkeypatch.setattr("backend.app.main.open_windows_controller", fail_if_called)

    with authorized_client(Config(tmp_path, backend_mode="device")) as (client, _boot, headers):
        health = client.get(API + "/health", headers=headers).json()
        snapshot = client.get(API + "/snapshot", headers=headers).json()
        assert component(health, "Controller")["status"] == "Unavailable"
        assert component(health, "Controller")["cause_codes"] == ["NOT_READY"]
        assert component(snapshot, "Controller")["status"] == "Unavailable"
        assert component(snapshot, "Controller")["cause_codes"] == ["NOT_READY"]
        assert opened is False


def test_ble_terminal_live_proximity_advisory_transitions_and_preserves_command_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = FakeTerminalTransport()

    @contextmanager
    def open_transport():
        if not transport.connected:
            raise OSError("Unavailable")
        yield transport

    monkeypatch.setattr("backend.app.webcam.directshow_devices", lambda: [])
    devices = [device(1)]
    controller = Controller(SERIAL, 0.18, lambda: nullcontext(lambda: fresh_reports(devices)))
    monkeypatch.setattr(realtime, "VisionProcess", partial(realtime.VisionProcess, target=controlled_worker))
    assets = tmp_path / "assets"
    assets.mkdir()

    config = Config(tmp_path, backend_mode="ble_terminal", yoloe_assets=assets, controller_serial=SERIAL)
    with authorized_client(config, ble_terminal_transport=open_transport, controller=controller) as (client, boot, headers):
        submit(client, headers)
        wait_for(client, "/health", headers, lambda data: (
            component(data, "Command")["status"] == "Ready"
            and component(data, "Controller")["status"] == "Ready"
            and component(data, "AI")["status"] == "Ready"
            and component(data, "RobotVideo")["status"] == "Ready"
        ))

        def ticket(channel: str) -> list[str]:
            resp = client.post(
                API + "/websocket-tickets",
                headers=headers,
                json={"client_id": boot["client_id"], "channel": channel},
            )
            assert resp.status_code == 200
            return ["laf.v1", "laf.ticket." + resp.json()["ticket"]]

        ws_base = BASE.replace("http://", "ws://") + API
        with (
            client.websocket_connect(ws_base + "/events", headers=dict(ORIGIN), subprotocols=ticket("events")) as events,
            client.websocket_connect(ws_base + "/video/robot", headers=dict(ORIGIN), subprotocols=ticket("robot-video")) as video,
        ):
            initial = events.receive_json()
            assert initial["type"] == "snapshot"
            lease = client.post(API + "/control-lease", headers=headers, json=acquire_body(boot)).json()
            assert "client_lease_id" in lease
            raw_frame = video.receive_bytes()
            header_len = int.from_bytes(raw_frame[:4], "big")
            metadata = json.loads(raw_frame[4:4 + header_len])
            hb_seq = 1
            events.send_json(heartbeat(boot, lease, hb_seq, metadata))
            ready_snap = wait_for(client, "/snapshot", headers, lambda s: s["readiness"]["can_start"]["Controller"] is True)
            assert ready_snap["readiness"]["can_start"]["Controller"] is True

            # D:150 -> Warning, warning_latched=True, distance_mm=150, proximity_warning_changed emitted.
            transport.push_rx(b"\nD:150\n")
            warn_snap = wait_for(client, "/snapshot", headers, lambda s: s["proximity"]["state"] == "Warning")
            assert warn_snap["proximity"]["distance_mm"] == 150
            assert warn_snap["proximity"]["warning_latched"] is True
            assert warn_snap["readiness"]["can_start"]["Controller"] is True
            warning_event = None
            for _ in range(20):
                msg = events.receive_json()
                if msg["type"] == "proximity_warning_changed" and msg["payload"]["proximity"]["state"] == "Warning":
                    warning_event = msg
                    break
            assert warning_event is not None
            validate("EventEnvelope", warning_event)
            assert warning_event["payload"]["proximity"]["distance_mm"] == 150
            assert warning_event["payload"]["proximity"]["warning_latched"] is True

            # D:ERR -> Unknown, distance_mm=None, warning_latched=True, Command & can_start unaffected.
            hb_seq += 1
            events.send_json(heartbeat(boot, lease, hb_seq, metadata))
            transport.push_rx(b"D:ERR\n")
            err_snap = wait_for(client, "/snapshot", headers, lambda s: s["proximity"]["state"] == "Unknown")
            assert err_snap["proximity"]["distance_mm"] is None
            assert err_snap["proximity"]["warning_latched"] is True
            assert component(err_snap, "Command")["status"] == "Ready"
            assert err_snap["readiness"]["can_start"]["Controller"] is True
            assert err_snap["readiness"]["can_resume"] is False

            # Two D:350 samples keep Warning / warning_latched=True.
            transport.push_rx(b"D:350\nD:350\n")
            two_snap = wait_for(client, "/snapshot", headers, lambda s: s["proximity"]["distance_mm"] == 350)
            assert two_snap["proximity"]["state"] == "Warning"
            assert two_snap["proximity"]["warning_latched"] is True

            # 3rd consecutive D:350 transitions to Clear, warning_latched=False, distance_mm=350.
            transport.push_rx(b"D:350\n")
            clear_snap = wait_for(client, "/snapshot", headers, lambda s: s["proximity"]["state"] == "Clear")
            assert clear_snap["proximity"]["warning_latched"] is False
            assert clear_snap["proximity"]["distance_mm"] == 350
            assert component(clear_snap, "Command")["status"] == "Ready"

            # Freshness timeout (> 1000 ms deadline) drops to Unknown without disturbing Command readiness.
            transport.push_rx(b"D:150\n")
            wait_for(client, "/snapshot", headers, lambda s: s["proximity"]["state"] == "Warning")
            sleep(1.1)
            stale_snap = wait_for(client, "/snapshot", headers, lambda s: s["proximity"]["state"] == "Unknown")
            assert stale_snap["proximity"]["distance_mm"] is None
            assert stale_snap["proximity"]["warning_latched"] is True
            assert component(stale_snap, "Command")["status"] == "Ready"

            # BLE disconnect sets proximity to Unknown (preserving warning_latched).
            transport.push_rx(b"D:350\nD:350\nD:350\n")
            wait_for(client, "/snapshot", headers, lambda s: s["proximity"]["state"] == "Clear")
            transport.push_rx(b"D:150\n")
            wait_for(client, "/snapshot", headers, lambda s: s["proximity"]["state"] == "Warning")
            transport.connected = False
            disc_snap = wait_for(client, "/snapshot", headers, lambda s: s["proximity"]["state"] == "Unknown")
            assert disc_snap["proximity"]["warning_latched"] is True
            assert disc_snap["proximity"]["distance_mm"] is None


def test_ble_terminal_proximity_failure_never_blocks_motor_commands() -> None:
    transport = FakeTerminalTransport()

    @contextmanager
    def open_transport():
        yield transport

    link = BleTerminalCommandLink(open_transport, renew_interval=0.02)
    link.start()
    try:
        wait_until(lambda: link.probe() and transport.writes == [STOP_BYTE])
        transport.push_rx(b"D:ERR\nD:0\nD:6001\n")
        wait_until(lambda: len(link.take_proximity()) >= 3)
        for direction, expected in DIRECTION_BYTES.items():
            before = len(transport.writes)
            assert link.pulse(1, direction, monotonic() + 1.0) is None
            wait_until(lambda: len(transport.writes) > before and link.output == direction)
            assert transport.writes[-1] == expected
        before = len(transport.writes)
        link.revoke(1, "InputReleased")
        wait_until(lambda: len(transport.writes) > before and transport.writes[-1] == STOP_BYTE)
        assert link.probe() is True
    finally:
        link.close()


class LoopbackMjpegServer:
    def __init__(self, jpeg: bytes, boot_id: str | None = None) -> None:
        self.jpeg = jpeg
        self.boot_id = boot_id or token_hex(16)
        self.online = False
        self.connections = 0
        self._capture_seq = 0
        self._last_capture_us = -1
        self._lock = Lock()
        self._stop = Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(0.05)
        self.port = self._sock.getsockname()[1]
        self._thread = Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            self.connections += 1
            Thread(target=self._handle_client, args=(conn,), daemon=True).start()

    def _read_request(self, conn: socket.socket) -> tuple[str, dict[str, str]] | None:
        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            try:
                chunk = conn.recv(2048)
            except OSError:
                return None
            if not chunk:
                return None
            buf.extend(chunk)
            if len(buf) > 8192:
                return None
        head = bytes(buf[:buf.index(b"\r\n\r\n")]).decode("ascii", errors="replace")
        lines = head.split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) < 2 or parts[0] != "GET":
            return None
        target = parts[1].split("?", 1)[0]
        headers: dict[str, str] = {}
        for line in lines[1:]:
            name, sep, value = line.partition(":")
            if sep:
                headers[name.strip().lower()] = value.strip()
        return target, headers

    def _handle_client(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(0.2)
            try:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            parsed = self._read_request(conn)
            if parsed is None:
                return
            rx_us = int(perf_counter() * 1_000_000)
            target, headers = parsed
            if not self.online:
                return
            if target == "/clock":
                tx_us = max(rx_us, int(perf_counter() * 1_000_000))
                body = json.dumps({
                    "boot_id": self.boot_id,
                    "camera_rx_us": rx_us,
                    "camera_tx_us": tx_us,
                }).encode("utf-8")
                head_lines = [
                    "HTTP/1.1 200 OK",
                    "Content-Type: application/json",
                    "Cache-Control: no-store",
                    f"X-LAF-Boot-Id: {self.boot_id}",
                    f"X-LAF-Clock-Rx-Us: {rx_us}",
                    f"X-LAF-Clock-Tx-Us: {tx_us}",
                ]
                if "x-laf-request" in headers:
                    head_lines.append(f"X-LAF-Request: {headers['x-laf-request']}")
                head_lines.append(f"Content-Length: {len(body)}")
                head_lines.append("Connection: close")
                response = ("\r\n".join(head_lines) + "\r\n\r\n").encode("ascii") + body
                try:
                    conn.sendall(response)
                except OSError:
                    return
                return
            if target != "/stream":
                return
            boundary = "123456789000000000000987654321"
            head = (
                f"HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace;boundary={boundary}\r\n"
                "Transfer-Encoding: chunked\r\nCache-Control: no-store\r\n\r\n"
            ).encode("ascii")
            try:
                conn.sendall(head)
                while not self._stop.is_set() and self.online:
                    with self._lock:
                        self._capture_seq += 1
                        seq = self._capture_seq
                        capture_us = max(self._last_capture_us + 1, int(perf_counter() * 1_000_000))
                        self._last_capture_us = capture_us
                    part_headers = (
                        "Content-Type: image/jpeg\r\n"
                        f"Content-Length: {len(self.jpeg)}\r\n"
                        f"X-LAF-Boot-Id: {self.boot_id}\r\n"
                        f"X-LAF-Capture-Seq: {seq}\r\n"
                        f"X-LAF-Capture-Us: {capture_us}\r\n\r\n"
                    ).encode("ascii")
                    for payload in (
                        f"\r\n--{boundary}\r\n".encode("ascii"),
                        part_headers,
                        self.jpeg,
                    ):
                        conn.sendall(f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n")
                    sleep(0.04)
            except OSError:
                return

    def close(self) -> None:
        self._stop.set()
        self._sock.close()
        self._thread.join(timeout=1.0)


def test_ble_terminal_live_http_camera_lifecycle_and_device_mode_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = FakeTerminalTransport()

    @contextmanager
    def open_transport():
        yield transport

    monkeypatch.setattr("backend.app.webcam.directshow_devices", lambda: [])
    devices = [device(1)]
    controller = Controller(SERIAL, 0.18, lambda: nullcontext(lambda: fresh_reports(devices)), clock=perf_counter)
    monkeypatch.setattr(realtime, "VisionProcess", partial(realtime.VisionProcess, target=controlled_worker))
    assets = tmp_path / "assets"
    assets.mkdir()

    out = BytesIO()
    Image.new("RGB", (320, 240), (15, 80, 160)).save(out, "JPEG")
    live_jpeg = out.getvalue()

    server = LoopbackMjpegServer(live_jpeg)
    camera_url = f"http://127.0.0.1:{server.port}/stream"
    try:
        # 1. Offline camera stays Unavailable without falling back to robot.jpg.
        cam_root = tmp_path / "ble_cam"
        cam_root.mkdir()
        config = Config(
            cam_root, backend_mode="ble_terminal", yoloe_assets=assets,
            controller_serial=SERIAL, robot_camera_url=camera_url,
        )
        with authorized_client(config, ble_terminal_transport=open_transport, controller=controller) as (client, boot, headers):
            assert boot["qualification_profile"]["profile_id"] == "ble-terminal-camera-v1"
            assert boot["qualification_profile"]["evidence_kind"] == "Fixture"
            assert boot["qualification_profile"]["display_deadline_ms"] == 1200
            assert boot["qualification_profile"]["capture_age_limit_ms"] == 1500
            saved = submit(client, headers)
            assert saved.status_code == 201, saved.json()
            obj = saved.json()["result"]["object"]

            initial_health = client.get(API + "/health", headers=headers).json()
            assert component(initial_health, "RobotVideo")["status"] == "Unavailable"
            assert component(initial_health, "RobotVideo")["cause_codes"] == ["NOT_READY"]

            # 2. Bring camera online -> RobotVideo Ready and /video/robot delivers live JPEG.
            server.online = True
            wait_for(client, "/health", headers, lambda data: (
                component(data, "RobotVideo")["status"] == "Ready"
                and component(data, "Command")["status"] == "Ready"
                and component(data, "Controller")["status"] == "Ready"
                and component(data, "AI")["status"] == "Ready"
            ))

            def ticket(channel: str) -> list[str]:
                resp = client.post(
                    API + "/websocket-tickets",
                    headers=headers,
                    json={"client_id": boot["client_id"], "channel": channel},
                )
                assert resp.status_code == 200
                return ["laf.v1", "laf.ticket." + resp.json()["ticket"]]

            ws_base = BASE.replace("http://", "ws://") + API
            with (
                client.websocket_connect(ws_base + "/events", headers=dict(ORIGIN), subprotocols=ticket("events")) as events,
                client.websocket_connect(ws_base + "/video/robot", headers=dict(ORIGIN), subprotocols=ticket("robot-video")) as video,
            ):
                assert events.receive_json()["type"] == "snapshot"
                lease = client.post(API + "/control-lease", headers=headers, json=acquire_body(boot)).json()
                raw_frame = video.receive_bytes()
                header_len = int.from_bytes(raw_frame[:4], "big")
                metadata = json.loads(raw_frame[4:4 + header_len])
                frame_jpeg = raw_frame[4 + header_len:]
                assert frame_jpeg == live_jpeg
                first_epoch = metadata["stream_epoch"]

                events.send_json(heartbeat(boot, lease, 1, metadata))
                wait_for(client, "/snapshot", headers, lambda s: s["readiness"]["can_start"]["Controller"] is True)
                started = client.post(
                    API + "/sessions",
                    headers=headers,
                    json={
                        "action_id": str(uuid4()),
                        "expected_revision": obj["revision"],
                        "client_id": boot["client_id"],
                        "client_lease_id": lease["client_lease_id"],
                        "object_id": obj["id"],
                        "control_mode": "Controller",
                    },
                )
                assert started.status_code in (200, 201), started.json()
                session = started.json()["result"]["session"]
                searching_snap = wait_for(client, "/snapshot", headers, lambda s: s["active_session"] is not None)
                gen = searching_snap["runtime"]["control_generation"]
                raw_frame_active = video.receive_bytes()
                hlen_active = int.from_bytes(raw_frame_active[:4], "big")
                meta_active = json.loads(raw_frame_active[4:4 + hlen_active])
                events.send_json(heartbeat(boot, lease, 2, meta_active, session_id=session["id"], control_generation=gen))
                wait_for(client, "/snapshot", headers, lambda s: component(s, "DisplayedRobotVideo")["status"] == "Ready")

                # 3. Disconnect camera -> RobotVideoUnavailable revokes active motion and pauses search.
                server.online = False
                dropped_snap = wait_for(client, "/snapshot", headers, lambda s: (
                    component(s, "RobotVideo")["status"] == "Unavailable"
                    and any(f["cause"] == "RobotVideoUnavailable" for f in s["failures"])
                ))
                assert dropped_snap["runtime"]["effective_session_state"] == "Paused"
                assert dropped_snap["runtime"]["motion_permission"] == "Disarmed"
                assert transport.writes[-1] == STOP_BYTE

            # 4. Reconnect camera -> RobotVideo becomes Ready again with a rotated stream_epoch.
            server.online = True
            wait_for(client, "/health", headers, lambda data: component(data, "RobotVideo")["status"] == "Ready")
            with (
                client.websocket_connect(ws_base + "/events", headers=dict(ORIGIN), subprotocols=ticket("events")) as _events2,
                client.websocket_connect(ws_base + "/video/robot", headers=dict(ORIGIN), subprotocols=ticket("robot-video")) as video2,
            ):
                raw_frame2 = video2.receive_bytes()
                header_len2 = int.from_bytes(raw_frame2[:4], "big")
                metadata2 = json.loads(raw_frame2[4:4 + header_len2])
                assert metadata2["stream_epoch"] != first_epoch
                assert raw_frame2[4 + header_len2:] == live_jpeg

        # 5. Unset LAF_ROBOT_CAMERA_URL preserves ble-terminal-v1 behavior.
        plain_root = tmp_path / "ble_plain"
        plain_root.mkdir()
        with authorized_client(Config(plain_root, backend_mode="ble_terminal"), ble_terminal_transport=open_transport) as (client, boot, _headers):
            assert boot["qualification_profile"]["profile_id"] == "ble-terminal-v1"

        # 6. device mode ignores LAF_ROBOT_CAMERA_URL completely.
        before_connections = server.connections
        device_root = tmp_path / "device_mode"
        device_root.mkdir()
        profile, interfaces, evidence, artifact = device_documents()
        write_device_documents(device_root, profile, interfaces, evidence, artifact)
        with authorized_client(Config(device_root, backend_mode="device", robot_camera_url=camera_url)) as (client, boot, headers):
            assert boot["qualification_profile"]["profile_id"] != "ble-terminal-camera-v1"
            dev_health = client.get(API + "/health", headers=headers).json()
            assert component(dev_health, "RobotVideo")["status"] == "Unavailable"
        assert server.connections == before_connections
    finally:
        server.close()


@pytest.mark.parametrize("folder", ["ble_terminal", "ble_terminal_camera"])
def test_ble_terminal_profiles_validate_with_hc_sr04_rated_range(folder: str) -> None:
    root = FIXTURES / folder
    document = json.loads((root / "profile.json").read_text(encoding="utf-8"))
    evidence, interfaces = ((root / name).read_text(encoding="utf-8").encode("utf-8")
                            for name in ("evidence.json", "interfaces.json"))
    profile = QualificationProfile.validate(document, evidence, interfaces)
    assert profile.values["evidence_kind"] == "Fixture"
    assert profile.bound("proximity_max_distance_mm") == 4000
    assert profile.bound("proximity_warning_mm") == 200
    assert profile.bound("proximity_clear_mm") == 300
    assert profile.bound("proximity_clear_samples") == 3
    assert profile.bound("proximity_sample_deadline_ms") == 1000


@pytest.mark.parametrize("selection", [BLE_TERMINAL_PROFILE_NAME, BLE_TERMINAL_CAMERA_PROFILE_NAME])
def test_ble_terminal_advisory_accepts_open_room_distances_and_fails_closed(selection: str) -> None:
    simulation = load_simulation(selection)
    assert simulation is not None
    advisory = ProximityAdvisory(simulation.profile)
    sequence = 0

    def observe(distance: int | None, at: float) -> dict[str, object]:
        nonlocal sequence
        sequence += 1
        advisory.observe(ProximitySample("ble-terminal-1", sequence, at, distance), at, 1_000_000)
        return advisory.payload

    now = 1.0
    for distance in (2001, 3000, 4000):
        now += 0.25
        payload = observe(distance, now)
    assert payload["state"] == "Clear" and payload["distance_mm"] == 4000

    now += 0.25
    assert observe(4001, now)["state"] == "Unknown"  # Beyond the HC-SR04 rated range.
    for distance in (2500, 3500):
        now += 0.25
        assert observe(distance, now)["state"] == "Unknown"
    now += 0.25
    assert observe(3999, now)["state"] == "Clear"

    now += 0.25
    payload = observe(None, now)  # D:ERR
    assert payload["state"] == "Unknown" and payload["distance_mm"] is None

    for distance in (150, 2001, 2001):
        now += 0.25
        payload = observe(distance, now)
    assert payload["state"] == "Warning" and payload["warning_latched"] is True
    now += 0.25
    assert observe(2001, now)["state"] == "Clear"

    advisory.expire(now + 1.0)  # Stale beyond proximity_sample_deadline_ms.
    assert advisory.payload["state"] == "Unknown" and advisory.payload["distance_mm"] is None


def test_ble_terminal_transport_subscribes_with_indicate_only_characteristic(caplog: pytest.LogCaptureFixture) -> None:
    pytest.importorskip("bleak")
    client = Mock(connect=AsyncMock(), start_notify=AsyncMock(), write_gatt_char=AsyncMock())
    characteristic = client.services.get_service.return_value.get_characteristic.return_value
    characteristic.properties = ["write-without-response", "indicate"]
    client.is_connected = True

    with caplog.at_level(logging.INFO, logger=ble_terminal_link.__name__), asyncio.Runner() as runner:
        transport = BleTerminalTransport(runner, client, 0.2)
        runner.run(transport.connect())
        client.start_notify.assert_awaited_once()
        assert client.start_notify.await_args.args[0] is characteristic
        assert transport.subscribed is True
        assert transport.properties == frozenset({"write-without-response", "indicate"})
        assert "indicate, write-without-response" in caplog.text

        client.start_notify.await_args.args[1](characteristic, bytearray(b"\nD:2500\n"))
        assert transport.read() == b"\nD:2500\n"


def test_ble_terminal_transport_warns_without_notify_or_indicate(caplog: pytest.LogCaptureFixture) -> None:
    pytest.importorskip("bleak")
    client = Mock(connect=AsyncMock(), start_notify=AsyncMock(), write_gatt_char=AsyncMock())
    characteristic = client.services.get_service.return_value.get_characteristic.return_value
    characteristic.properties = ["write"]
    client.is_connected = True

    with caplog.at_level(logging.INFO, logger=ble_terminal_link.__name__), asyncio.Runner() as runner:
        transport = BleTerminalTransport(runner, client, 0.2)
        runner.run(transport.connect())
        client.start_notify.assert_not_awaited()
        assert transport.subscribed is False
        assert "neither notify nor indicate" in caplog.text


@pytest.mark.parametrize("line, expected", [
    (b"D:150", ("valid", 150)),
    (b"D:4000\r", ("valid", 4000)),
    (b"D:4001", ("out_of_range", 4001)),
    (b"D:0", ("out_of_range", 0)),
    (b"D:ERR", ("error", None)),
    (b"S", ("other", None)),
    (b"D:12345", ("other", None)),
])
def test_classify_proximity_line(line: bytes, expected: tuple[str, int | None]) -> None:
    assert classify_proximity_line(line, 4000) == expected


def test_proximity_rx_diagnostics_log_transitions_without_per_sample_spam(caplog: pytest.LogCaptureFixture) -> None:
    logger = logging.getLogger("test.proximity.diagnostics")
    diagnostics = ProximityRxDiagnostics(4000, silence_seconds=2.0, logger=logger)
    with caplog.at_level(logging.INFO, logger=logger.name):
        diagnostics.connected(0.0)
        diagnostics.tick(1.0)
        assert caplog.records == []
        diagnostics.tick(2.5)
        diagnostics.tick(3.0)
        assert len(caplog.records) == 1 and "no BLE RX bytes" in caplog.text

        for index in range(20):
            diagnostics.raw(7)
            diagnostics.line(b"D:1500", 3.0 + index * 0.25)
            diagnostics.line(b"S", 3.0 + index * 0.25)  # Command echoes never change the state.
        assert len(caplog.records) == 2 and "valid HC-SR04 reading received (1500 mm)" in caplog.text

        for _ in range(5):
            diagnostics.line(b"D:ERR", 9.0)
        diagnostics.line(b"D:4500", 9.25)
        diagnostics.line(b"D:4700", 9.5)
        diagnostics.line(b"D:300", 9.75)
        messages = [record.getMessage() for record in caplog.records]
        assert len(messages) == 5
        assert "D:ERR received" in messages[2]
        assert "4500 mm is outside the advisory range 1..4000 mm" in messages[3]
        assert "valid HC-SR04 reading received (300 mm)" in messages[4]

        diagnostics.tick(12.0)
        diagnostics.tick(13.0)
        assert len(caplog.records) == 6 and "RX bytes received" in caplog.records[-1].getMessage()
        assert diagnostics.state == "silent"

        diagnostics.connected(20.0)  # A reconnect re-arms the first-reading diagnostic.
        diagnostics.line(b"D:300", 20.1)
        assert len(caplog.records) == 7


def test_ble_terminal_link_logs_proximity_rx_transitions_once(caplog: pytest.LogCaptureFixture) -> None:
    transport = FakeTerminalTransport()

    @contextmanager
    def open_transport():
        yield transport

    link = BleTerminalCommandLink(open_transport, renew_interval=0.02, advisory_max_mm=4000)
    with caplog.at_level(logging.INFO, logger=ble_terminal_link.__name__):
        link.start()
        try:
            wait_until(lambda: link.probe() and transport.writes == [STOP_BYTE])
            collected: list[ProximitySample | None] = []
            transport.push_rx(b"\nD:2500\n\nD:2600\n\nD:2700\n\nD:4500\n\nD:ERR\n")
            wait_until(lambda: (collected.extend(link.take_proximity()) or len(collected) >= 5))
            assert [sample.distance_mm for sample in collected if sample is not None] == [2500, 2600, 2700, 4500, None]
        finally:
            link.close()
    telemetry = [record.getMessage() for record in caplog.records if "proximity telemetry" in record.getMessage()]
    assert len(telemetry) == 3
    assert "(2500 mm)" in telemetry[0]
    assert "4500 mm is outside" in telemetry[1]
    assert "D:ERR" in telemetry[2]


class FakeDiagnosticTransport:
    def __init__(self, chunks: list[bytes], properties: frozenset[str] = frozenset({"write", "notify"})) -> None:
        self.properties = properties
        self.subscribed = bool({"notify", "indicate"} & properties)
        self._chunks = chunks
        self.writes: list[bytes] = []

    def wait(self, timeout: float) -> bool:
        return True

    def read(self) -> bytes:
        return self._chunks.pop(0) if self._chunks else b""

    def write(self, data: bytes) -> None:
        self.writes.append(data)


def test_diagnose_proximity_cli_is_read_only_and_reports_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = FakeDiagnosticTransport([b"S\nD:15", b"00\nD:ERR\n", b"D:4500\n"])
    opened: list[tuple[str | None, str]] = []

    @contextmanager
    def fake_open(address: str | None, name: str = "HC-05", **_: object):
        opened.append((address, name))
        yield transport

    ticks = iter(range(100))
    monkeypatch.setattr(ble_terminal_link, "open_ble_terminal", fake_open)
    lines: list[str] = []
    code = ble_terminal_link.diagnose_proximity(
        None, "HC-05", seconds=50, advisory_max_mm=4000, out=lines.append, clock=lambda: float(next(ticks)),
    )
    assert code == 0
    assert opened == [(None, "HC-05")]
    assert transport.writes == []  # The probe never sends motor or stop bytes.
    output = "\n".join(lines)
    assert "FFE1 properties: notify, write" in output
    assert "Subscribed to notify/indicate: True" in output
    assert "raw=b'D:1500' kind=valid value=1500 mm" in output
    assert "raw=b'D:ERR' kind=error" in output
    assert "raw=b'D:4500' kind=out_of_range value=4500 mm" in output
    assert "1 valid, 1 D:ERR, 1 out of range (1..4000 mm), 1 other lines" in output

    silent = FakeDiagnosticTransport([], frozenset({"write"}))
    monkeypatch.setattr(ble_terminal_link, "open_ble_terminal", lambda *_a, **_k: nullcontext(silent))
    assert ble_terminal_link.main(["--diagnose-proximity", "--seconds", "0.05"]) == 1
    assert silent.writes == []

    def unavailable(*_a: object, **_k: object):
        raise OSError("not found")

    monkeypatch.setattr(ble_terminal_link, "open_ble_terminal", unavailable)
    assert ble_terminal_link.main([]) == 2
