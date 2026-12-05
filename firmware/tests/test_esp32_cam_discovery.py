"""Unit tests for ESP32-CAM environment, toolchain, CH340 PnP, driver, and conflict discovery."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from firmware.esp32_cam_deploy.diagnostics import ExitCode, classify_esptool_failure, is_port_lock_message
from firmware.esp32_cam_deploy.discovery import (
    SerialPortInfo,
    detect_conflicting_processes,
    enumerate_serial_ports,
    find_arduino_cli,
    find_esptool,
    find_python_with_pyserial,
    inspect_ch340_driver,
    inspect_esp32_core,
    select_target_port,
)


def _completed(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def test_find_arduino_cli_and_esptool(tmp_path: Path, monkeypatch) -> None:
    cli_exe = tmp_path / "arduino-cli.exe"
    cli_exe.write_text("", encoding="utf-8")
    data_dir = tmp_path / "Arduino15"
    esptool_dir = data_dir / "packages" / "esp32" / "tools" / "esptool_py" / "5.3.1"
    esptool_dir.mkdir(parents=True)
    esptool_exe = esptool_dir / "esptool.exe"
    esptool_exe.write_text("", encoding="utf-8")

    monkeypatch.setenv("ARDUINO_CLI", str(cli_exe))
    monkeypatch.delenv("ESPTOOL_PATH", raising=False)

    def runner(cmd, env, timeout):
        exe = Path(cmd[0]).name
        if exe == "arduino-cli.exe" and cmd[1] == "version":
            return _completed("arduino-cli  Version: 1.6.0 Commit: deadbeef")
        if exe == "esptool.exe" and cmd[1] == "version":
            return _completed("esptool v5.3.1\n5.3.1")
        if exe == "esptool.exe" and cmd[1] == "--help":
            return _completed("Commands:\n write-flash\n verify-flash\n chip-id")
        return _completed(returncode=1)

    cli = find_arduino_cli(runner=runner)
    assert cli is not None
    assert cli.version == "1.6.0"

    tool = find_esptool(data_dir, runner=runner)
    assert tool is not None
    assert tool.version == "5.3.1"
    assert tool.supports_v5_subcommands is True


def test_inspect_esp32_core_validates_boards_and_headers(tmp_path: Path) -> None:
    data_dir = tmp_path / "Arduino15"
    core_root = data_dir / "packages" / "esp32" / "hardware" / "esp32" / "3.3.13"
    core_root.mkdir(parents=True)
    (core_root / "boards.txt").write_text("esp32cam.name=AI Thinker ESP32-CAM\n", encoding="utf-8")
    (core_root / "platform.txt").write_text("name=ESP32\n", encoding="utf-8")
    (core_root / "libraries" / "WiFi").mkdir(parents=True)
    inc = data_dir / "packages" / "esp32" / "tools" / "esp32-libs" / "3.3.13" / "include"
    inc.mkdir(parents=True)
    for hdr in ("esp_camera.h", "esp_http_server.h", "img_converters.h"):
        (inc / hdr).write_text("// header\n", encoding="utf-8")

    def runner(cmd, env, timeout):
        return _completed(json.dumps({"platforms": [{"id": "esp32:esp32", "installed_version": "3.3.13"}]}))

    from firmware.esp32_cam_deploy.discovery import ToolInfo

    ver, fqbn_ok, libs = inspect_esp32_core(ToolInfo("arduino-cli", "1.6.0"), data_dir, runner=runner)
    assert ver == "3.3.13"
    assert fqbn_ok is True
    assert all(libs.values())


def test_find_python_with_pyserial_skips_python_without_serial(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    venv_py = repo / ".local-runtime" / "venv" / "Scripts" / "python.exe"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("", encoding="utf-8")

    bad_py = tmp_path / "bad_python.exe"
    bad_py.write_text("", encoding="utf-8")
    monkeypatch.setenv("LAF_PYTHON", str(bad_py))

    def runner(cmd, env, timeout):
        if Path(cmd[0]) == bad_py:
            return _completed(stderr="ModuleNotFoundError: No module named 'serial'", returncode=1)
        if Path(cmd[0]) == venv_py:
            return _completed("3.5\n", returncode=0)
        return _completed(returncode=1)

    py_exe, ver = find_python_with_pyserial(repo_root=repo, runner=runner)
    assert py_exe == str(venv_py)
    assert ver == "3.5"


def test_enumerate_and_select_ch340_ports_handles_ghost_missing_and_ambiguous() -> None:
    pnp = [
        {
            "Name": "USB-SERIAL CH340 (COM5)",
            "Status": "OK",
            "DeviceID": r"USB\VID_1A86&PID_7523\5&5E7D000&0&5",
            "ConfigManagerErrorCode": 0,
        },
        {
            "Name": "USB-SERIAL CH340 (COM7)",
            "Status": "Unknown",
            "DeviceID": r"USB\VID_1A86&PID_7523\5&5E7D000&0&3",
            "ConfigManagerErrorCode": 24,
        },
    ]
    ports = enumerate_serial_ports(
        pnp_records=pnp,
        pyserial_ports=[("COM5", "USB-SERIAL CH340 (COM5)", "USB VID:PID=1A86:7523")],
    )
    assert len(ports) == 2
    selected, issue = select_target_port(ports)
    assert issue is None
    assert selected is not None and selected.port == "COM5" and selected.is_ch340

    # Ambiguous two active CH340 ports
    two_active = [
        selected,
        SerialPortInfo("COM6", "USB-SERIAL CH340", "VID:PID=1A86:7523", "DEV2", "1A86", "7523", True, "OK", 0, True),
    ]
    sel_ambig, err_ambig = select_target_port(two_active)
    assert sel_ambig is None
    assert err_ambig is not None and "Multiple active CH340 ports" in err_ambig

    # Override succeeds
    sel_override, err_override = select_target_port(two_active, requested_port="com6")
    assert err_override is None
    assert sel_override is not None and sel_override.port == "COM6"

    # Missing port
    sel_none, err_none = select_target_port([])
    assert sel_none is None
    assert err_none is not None and "No active USB-serial COM ports" in err_none


def test_inspect_ch340_driver_and_conflicting_processes() -> None:
    drv = inspect_ch340_driver(
        driver_records=[
            {
                "DeviceName": "USB-SERIAL CH340",
                "DeviceID": r"USB\VID_1A86&PID_7523\5&5E7D000&0&1",
                "DriverVersion": "3.9.2024.9",
                "DriverDate": "2024-09-16",
                "DriverProviderName": "wch.cn",
                "InfName": "oem115.inf",
                "IsSigned": True,
            }
        ]
    )
    assert drv is not None
    assert drv.driver_version == "3.9.2024.9"
    assert drv.inf_name == "oem115.inf"
    assert drv.device_id == r"USB\VID_1A86&PID_7523\5&5E7D000&0&1"
    assert drv.warning is not None and "3.9.2024.9" in drv.warning

    conflicts = detect_conflicting_processes(
        "COM5",
        process_records=[
            {"ProcessId": 100, "Name": "Arduino IDE.exe", "CommandLine": "Arduino IDE.exe"},
            {"ProcessId": 200, "Name": "python.exe", "CommandLine": "python monitor.py --port COM5"},
            {"ProcessId": 250, "Name": "smartscreen.exe", "CommandLine": "C:\\Windows\\System32\\smartscreen.exe -Embedding"},
            {"ProcessId": 300, "Name": "explorer.exe", "CommandLine": "explorer.exe"},
        ],
    )
    names = {c.name for c in conflicts}
    assert names == {"Arduino IDE.exe", "python.exe"}

    # Non-CH340 Ports driver returns None instead of emitting a CH340 warning
    assert inspect_ch340_driver(driver_records=[{"DeviceName": "Communications Port", "DriverVersion": "10.0.26100", "DriverProviderName": "Microsoft"}]) is None


def test_classify_esptool_failure_codes() -> None:
    assert classify_esptool_failure("could not open port 'COM5': PermissionError(13, 'Access is denied.')", 1)[0] == ExitCode.PORT_LOCKED
    assert classify_esptool_failure("A fatal error occurred: Failed to connect to ESP32: No serial data received.", 2)[0] == ExitCode.BOOTLOADER_BLOCKED
    assert classify_esptool_failure("Brownout detector was triggered", 1)[0] == ExitCode.BOOT_OR_POWER_FAULT
    assert classify_esptool_failure("Verify failed: digest mismatch", 1)[0] == ExitCode.FLASH_OR_VERIFY_FAILED
    assert is_port_lock_message("could not open port 'COM5': FileNotFoundError(2, 'The system cannot find the file specified.')") is False
    assert is_port_lock_message("could not open port 'COM5': PermissionError(13, 'Access is denied.')") is True
