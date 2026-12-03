import os
import re
from dataclasses import dataclass
from pathlib import Path

LOOPBACK = "127.0.0.1"


def serial_key(serial: str | None) -> str | None:
    if not serial:
        return None
    key = serial.lower().replace("-", "").replace(":", "")
    return key if re.fullmatch(r"[0-9a-f]{12}", key) and key != "000000000000" else None


def read_port(name: str, default: int) -> int:
    raw = os.environ.get(name, str(default))
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 5 or not 1 <= int(raw) <= 65535:
        raise ValueError(f"{name} must be an integer from 1 to 65535.")
    return int(raw)


@dataclass(frozen=True)
class Config:
    data_root: Path
    frontend_port: int = 3000
    backend_port: int = 8000
    simulation_profile: str | None = None
    yoloe_assets: Path | None = None
    recorded_robot_jpeg: Path | None = None
    webcam_device_path: str | None = None
    gesture_assets: Path | None = None
    controller_serial: str | None = None
    backend_mode: str | None = None
    ble_terminal_address: str | None = None
    ble_terminal_name: str = "HC-05"
    robot_camera_url: str | None = None

    @property
    def host(self) -> str:
        return f"{LOOPBACK}:{self.backend_port}"

    @property
    def origin(self) -> str:
        return f"http://{LOOPBACK}:{self.frontend_port}"

    @classmethod
    def from_environment(cls) -> "Config":
        local = os.environ.get("LOCALAPPDATA")
        if not local:
            raise ValueError("Set LOCALAPPDATA to the Windows user's local application data directory.")
        local_root = Path(local).resolve()
        root = Path(os.environ.get("LAF_DATA_ROOT", str(local_root / "LostAndFound")))
        if not root.is_absolute():
            raise ValueError("LAF_DATA_ROOT must be an absolute path inside LOCALAPPDATA.")
        root = root.resolve()
        repo = Path(__file__).resolve().parents[2]
        cloud_roots = [
            Path(value).resolve()
            for variable in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")
            if (value := os.environ.get(variable))
        ]
        if root == local_root or not root.is_relative_to(local_root) or any(
            root.is_relative_to(path) or path.is_relative_to(root) for path in [repo, *cloud_roots]
        ):
            raise ValueError("Use an application-specific LOCALAPPDATA directory outside source and synced folders.")
        frontend = read_port("LAF_FRONTEND_PORT", 3000)
        backend = read_port("LAF_BACKEND_PORT", 8000)
        if frontend == backend:
            raise ValueError("LAF_FRONTEND_PORT and LAF_BACKEND_PORT must be different.")
        mode = os.environ.get("LAF_BACKEND_MODE")
        if mode not in (None, "fixture", "device", "ble_terminal"):
            raise ValueError("LAF_BACKEND_MODE must be fixture, device, or ble_terminal.")
        assets = os.environ.get("LAF_YOLOE_ASSETS")
        robot = os.environ.get("LAF_RECORDED_ROBOT_JPEG")
        gesture_assets = os.environ.get("LAF_GESTURE_ASSETS")
        ble_address = (os.environ.get("LAF_BLE_ADDRESS") or "").strip() or None
        ble_name = (os.environ.get("LAF_BLE_NAME") or "HC-05").strip() or "HC-05"
        raw_camera_url = (os.environ.get("LAF_ROBOT_CAMERA_URL") or "").strip() or None
        if raw_camera_url is not None:
            from .esp32_http_camera import parse_robot_camera_url

            raw_camera_url = parse_robot_camera_url(raw_camera_url).url
        controller_serial = (os.environ.get("LAF_CONTROLLER_SERIAL") or "").strip() or None
        return cls(root, frontend, backend, os.environ.get("LAF_SIMULATION_PROFILE"),
                   Path(assets).absolute() if assets else None, Path(robot).absolute() if robot else None,
                   os.environ.get("LAF_WEBCAM_DEVICE_PATH"), Path(gesture_assets).absolute() if gesture_assets else None,
                   controller_serial, mode, ble_address, ble_name, raw_camera_url)
