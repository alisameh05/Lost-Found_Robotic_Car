"""End-to-end mocked CLI workflow tests verifying exit codes and reports."""

from __future__ import annotations

import json
from pathlib import Path

from firmware.esp32_cam_deploy import __main__ as cli
from firmware.esp32_cam_deploy.compiler import BuildArtifact, FlashSegment
from firmware.esp32_cam_deploy.diagnostics import ExitCode
from firmware.esp32_cam_deploy.discovery import DiscoveryResult, SerialPortInfo, ToolInfo
from firmware.esp32_cam_deploy.flasher import FlashResult
from firmware.esp32_cam_deploy.serial_control import (
    BootloaderResult,
    UartLivenessCapture,
    UartLivenessResult,
    UartSniffResult,
    parse_boot_log,
)
from firmware.esp32_cam_deploy.validator import EndpointValidationResult


def _discovery(tmp_path: Path, *, port_present: bool = True, missing: list[str] | None = None) -> DiscoveryResult:
    sketch = tmp_path / "sketch.ino"
    sketch.write_text('#define WIFI_SSID "YOUR_WIFI_SSID"\n#define WIFI_PASSWORD "YOUR_WIFI_PASSWORD"\n', encoding="utf-8")
    port = (
        SerialPortInfo("COM5", "USB-SERIAL CH340 (COM5)", "VID:PID=1A86:7523", "DEV1", "1A86", "7523", True, "OK", 0, True)
        if port_present
        else None
    )
    return DiscoveryResult(
        repo_root=str(tmp_path / "repo"),
        sketch_path=str(sketch),
        sketch_exists=True,
        arduino_cli=ToolInfo("arduino-cli.exe", "1.6.0"),
        arduino_data_dir=str(tmp_path / "Arduino15"),
        esp32_core_version="3.3.13",
        esp32cam_fqbn_valid=True,
        required_libraries_present={"WiFi": True, "esp_camera": True, "esp_http_server": True, "img_converters": True},
        esptool=ToolInfo("esptool.exe", "5.3.1", True),
        python_executable="python.exe",
        pyserial_version="3.5",
        ports=[port] if port else [],
        selected_port=port,
        driver=None,
        conflicting_processes=[],
        missing_components=missing or [],
        port_issue=None if port else "No active USB-serial COM ports detected.",
    )


def _build_artifact(tmp_path: Path) -> BuildArtifact:
    return BuildArtifact(
        fqbn="esp32:esp32:esp32cam",
        build_path=str(tmp_path / "build"),
        flash_mode="dio",
        flash_freq="80m",
        flash_size="4MB",
        max_app_bytes=3145728,
        app_size_bytes=1000,
        app_sha256="deadbeef",
        psram_enabled=True,
        pins_verified=True,
        credential_source="cli",
        segments=[FlashSegment("0x10000", str(tmp_path / "app.bin"), 1000, "deadbeef")],
    )


def test_cli_full_success_redacts_secrets_and_prints_launch_command(tmp_path: Path, monkeypatch, capsys) -> None:
    disc = _discovery(tmp_path)
    monkeypatch.setattr(cli, "discover_environment", lambda **kw: disc)
    monkeypatch.setattr(cli, "sniff_uart0", lambda port: UartSniffResult(True, False, 0, ""))
    monkeypatch.setattr(cli, "compile_sketch", lambda **kw: _build_artifact(tmp_path))
    monkeypatch.setattr(
        cli,
        "enter_bootloader",
        lambda **kw: BootloaderResult(True, "esptool_cfg_prolonged_050", "default-reset"),
    )
    monkeypatch.setattr(
        cli,
        "flash_and_verify",
        lambda **kw: FlashResult(True, True, 115200, ExitCode.SUCCESS),
    )
    monkeypatch.setattr(
        cli,
        "monitor_boot_log",
        lambda **kw: (
            True,
            parse_boot_log(
                "ESP32-CAM Serial Terminal HTTP/MJPEG starting...\n"
                "Camera sensor PID: 0x0026 (PSRAM: yes)\n"
                "Camera config: resolution=640x480, pixel_format=JPEG, jpeg_quality=14, fb_count=2, "
                "boot_id=0123456789abcdef0123456789abcdef\n"
                "Wi-Fi connected. IP: 192.168.1.77\n"
                "Preview page: http://192.168.1.77/\n"
                "Single JPEG: http://192.168.1.77/capture\n"
                "MJPEG stream: http://192.168.1.77:81/stream\n"
            ),
        ),
    )
    monkeypatch.setattr(
        cli,
        "validate_camera_endpoints",
        lambda ip, **kw: EndpointValidationResult(
            True, ip, True, True, 38400, (640, 480), True, 5, True, (640, 480),
            f"http://{ip}:81/stream", f"http://{ip}/capture", [],
            stream_fps=20.0, stream_frame_min_bytes=36000, stream_frame_median_bytes=38400.0,
            stream_frame_max_bytes=41000,
        ),
    )

    log_dir = tmp_path / "logs"
    report_path = tmp_path / "report.json"
    rc = cli.run_cli(
        [
            "--wifi-ssid", "MyLabSSID",
            "--wifi-password", "MyUltraSecret99",
            "--log-dir", str(log_dir),
            "--json-report", str(report_path),
        ],
        repo_root=tmp_path / "repo",
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert "./launch.ps1 -BluetoothTerminal -RobotCameraUrl http://192.168.1.77:81/stream" in captured.out
    assert "MyUltraSecret99" not in captured.out
    report_text = report_path.read_text(encoding="utf-8")
    assert "MyUltraSecret99" not in report_text
    assert json.loads(report_text)["classification"] == "SUCCESS"


def test_cli_returns_distinct_exit_codes_for_fault_modes(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    log_dir = tmp_path / "logs"

    # 1. PORT_LOCKED (12)
    monkeypatch.setattr(cli, "discover_environment", lambda **kw: _discovery(tmp_path))
    monkeypatch.setattr(cli, "sniff_uart0", lambda port: UartSniffResult(False, True, 0, "", "Access is denied"))
    assert cli.run_cli(["--diagnose-only", "--log-dir", str(log_dir)], repo_root=repo) == int(ExitCode.PORT_LOCKED)

    # 2. BOOTLOADER_BLOCKED (14) including liveness probe, line_control_errors, and reopen_glitch_detected
    monkeypatch.setattr(cli, "sniff_uart0", lambda port: UartSniffResult(True, False, 0, ""))
    monkeypatch.setattr(cli, "compile_sketch", lambda **kw: _build_artifact(tmp_path))
    liveness = UartLivenessResult(
        classification="silent",
        captures={
            115200: UartLivenessCapture(115200, True, False, 0, ""),
            74880: UartLivenessCapture(74880, True, False, 0, ""),
        },
        total_bytes=0,
    )
    monkeypatch.setattr(
        cli,
        "enter_bootloader",
        lambda **kw: BootloaderResult(
            False,
            None,
            "no-reset",
            hardware_blocked=True,
            error="No ROM sync",
            liveness_probe=liveness,
            line_control_errors=["SetCommState failed (WinError 31)"],
            reopen_glitch_detected=True,
        ),
    )
    blocked_report = tmp_path / "blocked-report.json"
    assert (
        cli.run_cli(
            [
                "--wifi-ssid", "Net",
                "--wifi-password", "Password1",
                "--log-dir", str(log_dir),
                "--json-report", str(blocked_report),
            ],
            repo_root=repo,
        )
        == int(ExitCode.BOOTLOADER_BLOCKED)
    )
    blocked_payload = json.loads(blocked_report.read_text(encoding="utf-8"))
    bl = blocked_payload["serial_diagnostics"]["bootloader"]
    assert bl["liveness_probe"]["classification"] == "silent"
    assert bl["line_control_errors"] == ["SetCommState failed (WinError 31)"]
    assert bl["reopen_glitch_detected"] is True

    # 3. BOOT_OR_POWER_FAULT (16) on brownout
    monkeypatch.setattr(cli, "enter_bootloader", lambda **kw: BootloaderResult(True, "default", "default-reset"))
    monkeypatch.setattr(cli, "flash_and_verify", lambda **kw: FlashResult(True, True, 115200, ExitCode.SUCCESS))
    monkeypatch.setattr(
        cli,
        "monitor_boot_log",
        lambda **kw: (True, parse_boot_log("Brownout detector was triggered\nrst:0xf\nrst:0xf\nrst:0xf")),
    )
    assert (
        cli.run_cli(
            ["--wifi-ssid", "Net", "--wifi-password", "Password1", "--log-dir", str(log_dir)],
            repo_root=repo,
        )
        == int(ExitCode.BOOT_OR_POWER_FAULT)
    )

    # 4. CAMERA_INIT_FAILED (17)
    monkeypatch.setattr(
        cli,
        "monitor_boot_log",
        lambda **kw: (
            True,
            parse_boot_log("ESP32-CAM Serial Terminal HTTP/MJPEG starting...\nCamera init failed with error 0x106\n"),
        ),
    )
    assert (
        cli.run_cli(
            ["--wifi-ssid", "Net", "--wifi-password", "Password1", "--log-dir", str(log_dir)],
            repo_root=repo,
        )
        == int(ExitCode.CAMERA_INIT_FAILED)
    )

    # 5. SAFETY_ABORT (19) on unconfirmed erase or in-repo report/config paths
    assert (
        cli.run_cli(["--allow-full-erase", "--log-dir", str(log_dir)], repo_root=repo)
        == int(ExitCode.SAFETY_ABORT)
    )
    assert (
        cli.run_cli(["--json-report", str(repo / "report.json"), "--log-dir", str(log_dir)], repo_root=repo)
        == int(ExitCode.SAFETY_ABORT)
    )
    assert (
        cli.run_cli(["--wifi-config-path", str(repo / "wifi.json"), "--log-dir", str(log_dir)], repo_root=repo)
        == int(ExitCode.SAFETY_ABORT)
    )
