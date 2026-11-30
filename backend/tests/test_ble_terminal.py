import asyncio
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend.app.ble_link import CHARACTERISTIC, SERVICE
from backend.app.ble_terminal_link import (
    DIRECTION_BYTES,
    STOP_BYTE,
    BleTerminalCommandLink,
    BleTerminalTransport,
    normalize_ble_address,
)
from backend.app.config import Config
from backend.app.gestures import Pose
from backend.app.main import create_app
from backend.tests.device_documents import device_documents, write_device_documents
from backend.tests.test_realtime import auth, validate, wait_for
from backend.tests.test_records import BASE, ORIGIN, wait_for_health

API = "/api/v1"


class FakeTerminalTransport:
    def __init__(self) -> None:
        self.writes: list[bytes] = []
        self.connected = True
        self.wrote = Event()

    def write(self, data: bytes) -> None:
        if not self.connected:
            raise OSError("Disconnected")
        self.writes.append(data)
        self.wrote.set()

    def poll(self) -> bool:
        return self.connected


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


def test_ble_terminal_transport_writes_ascii_and_detects_disconnect() -> None:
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

        transport.write(b"F")
        client.write_gatt_char.assert_awaited_once_with(characteristic, b"F", response=True)

        client.write_gatt_char.side_effect = bleak.BleakError("Dropped")
        with pytest.raises(OSError):
            transport.write(b"S")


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


def component(view: dict, name: str) -> dict:
    return next(row for row in view["readiness"]["components"] if row["component"] == name)


@contextmanager
def authorized_client(config: Config, **app_kwargs: object):
    with TestClient(create_app(config, **app_kwargs), base_url=BASE) as client:
        boot = client.get(API + "/bootstrap", headers=ORIGIN).json()
        headers = auth(boot)
        wait_for_health(client, headers)
        yield client, boot, headers


def test_ble_terminal_app_exposes_profile_and_live_command_readiness(tmp_path: Path) -> None:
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
