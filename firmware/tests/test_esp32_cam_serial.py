"""Mocked serial and esptool tests for DTR/RTS safety, bootloader ladder, and boot-log parsing."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from firmware.esp32_cam_deploy.diagnostics import DiagnosticLogger
from firmware.esp32_cam_deploy.serial_control import (
    enter_bootloader,
    generate_esptool_cfg,
    open_serial_safe,
    parse_boot_log,
    post_upload_reset,
)


class FakeSerial:
    """In-memory serial port recording pre-open dtr/rts assignments and pulse sequences."""

    def __init__(self, *, rx_chunks: list[bytes] | None = None, fail_open_times: int = 0, always_lock: bool = False):
        self.port: str | None = None
        self.baudrate: int = 9600
        self.timeout: float | None = None
        self._dtr: bool = True
        self._rts: bool = True
        self.is_open: bool = False
        self.events: list[tuple[str, object]] = []
        self._rx_chunks = list(rx_chunks or [])
        self._fail_open_times = fail_open_times
        self._always_lock = always_lock

    @property
    def dtr(self) -> bool:
        return self._dtr

    @dtr.setter
    def dtr(self, value: bool) -> None:
        self._dtr = value
        self.events.append(("dtr", value))

    @property
    def rts(self) -> bool:
        return self._rts

    @rts.setter
    def rts(self, value: bool) -> None:
        self._rts = value
        self.events.append(("rts", value))

    def open(self) -> None:
        self.events.append(("open", (self._dtr, self._rts)))
        if self._always_lock:
            raise PermissionError("Access is denied.")
        if self._fail_open_times > 0:
            self._fail_open_times -= 1
            raise PermissionError("Access is denied.")
        self.is_open = True

    def close(self) -> None:
        self.events.append(("close", None))
        self.is_open = False

    def reset_input_buffer(self) -> None:
        self.events.append(("reset_input_buffer", None))

    def read(self, size: int = 1) -> bytes:
        if self._rx_chunks:
            return self._rx_chunks.pop(0)
        return b""


def test_open_serial_safe_sets_dtr_rts_false_before_open_and_retries_once_on_lock() -> None:
    created: list[FakeSerial] = []
    sleeps: list[float] = []

    def factory() -> FakeSerial:
        inst = FakeSerial(fail_open_times=1 if len(created) == 0 else 0)
        created.append(inst)
        return inst

    ser = open_serial_safe("COM5", serial_factory=factory, sleep_fn=sleeps.append)
    assert len(created) == 2
    assert sleeps == [1.0]
    # On the successful open, dtr=False and rts=False preceded ("open", (False, False))
    open_ev = next(ev for ev in ser.events if ev[0] == "open")  # type: ignore[attr-defined]
    assert open_ev == ("open", (False, False))


def test_generate_esptool_cfg_contains_expected_ini_keys() -> None:
    cfg = generate_esptool_cfg(
        reset_delay=0.5,
        connect_attempts=5,
        custom_reset_sequence="D0|R1|W0.5|D1|R0|W0.2|D0",
    )
    assert "[esptool]" in cfg
    assert "reset_delay = 0.50" in cfg
    assert "connect_attempts = 5" in cfg
    assert "custom_reset_sequence = D0|R1|W0.5|D1|R0|W0.2|D0" in cfg
    assert "custom_hard_reset_sequence = R1|W0.1|R0" in cfg


def test_enter_bootloader_progresses_to_esptool_cfg_when_default_reset_fails(tmp_path: Path) -> None:
    logger = DiagnosticLogger(tmp_path / "logs")
    seen_cfgs: list[str] = []

    def runner(cmd, env, timeout):
        cfg_file = env.get("ESPTOOL_CFGFILE") if env else None
        if cfg_file and os.path.exists(cfg_file):
            seen_cfgs.append(Path(cfg_file).read_text(encoding="utf-8"))
            return subprocess.CompletedProcess(cmd, 0, stdout="Chip ID: 0x00abcdef", stderr="")
        return subprocess.CompletedProcess(
            cmd, 2, stdout="", stderr="Failed to connect to ESP32: No serial data received."
        )

    res = enter_bootloader(esptool_path="esptool.exe", port="COM5", logger=logger, runner=runner)
    assert res.synced is True
    assert res.strategy_used == "esptool_cfg_delay_025"
    assert res.before_mode == "default-reset"
    assert res.esptool_cfg_content is not None
    assert len(seen_cfgs) == 1


def test_enter_bootloader_uses_pyserial_banner_then_no_reset(tmp_path: Path) -> None:
    logger = DiagnosticLogger(tmp_path / "logs")
    tick = [0.0]

    def clock() -> float:
        tick[0] += 0.2
        return tick[0]

    def runner(cmd, env, timeout):
        if "--before" in cmd and cmd[cmd.index("--before") + 1] == "no-reset":
            return subprocess.CompletedProcess(cmd, 0, stdout="Chip ID: 0x1234", stderr="")
        return subprocess.CompletedProcess(
            cmd, 2, stdout="", stderr="Failed to connect to ESP32: No serial data received."
        )

    def factory() -> FakeSerial:
        return FakeSerial(rx_chunks=[b"rst:0x1 (POWERON_RESET),boot:0x3 (DOWNLOAD_BOOT)\r\nwaiting for download\r\n"])

    res = enter_bootloader(
        esptool_path="esptool.exe",
        port="COM5",
        logger=logger,
        runner=runner,
        serial_factory=factory,
        sleep_fn=lambda _: None,
        clock_fn=clock,
    )
    assert res.synced is True
    assert res.before_mode == "no-reset"
    assert res.strategy_used == "pyserial_std_100ms"


def test_enter_bootloader_reports_hardware_blocked_when_all_software_strategies_fail(tmp_path: Path) -> None:
    logger = DiagnosticLogger(tmp_path / "logs")
    tick = [0.0]

    def clock() -> float:
        tick[0] += 0.3
        return tick[0]

    def runner(cmd, env, timeout):
        return subprocess.CompletedProcess(
            cmd, 2, stdout="", stderr="Failed to connect to ESP32: No serial data received."
        )

    res = enter_bootloader(
        esptool_path="esptool.exe",
        port="COM5",
        logger=logger,
        runner=runner,
        serial_factory=lambda: FakeSerial(),
        sleep_fn=lambda _: None,
        clock_fn=clock,
    )
    assert res.synced is False
    assert res.hardware_blocked is True
    assert len(res.attempts) >= 9


def test_post_upload_reset_falls_back_to_pyserial_rts_pulse(tmp_path: Path) -> None:
    logger = DiagnosticLogger(tmp_path / "logs")
    created: list[FakeSerial] = []

    def factory() -> FakeSerial:
        inst = FakeSerial()
        created.append(inst)
        return inst

    def runner(cmd, env, timeout):
        return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="No serial data received.")

    ok, method = post_upload_reset(
        esptool_path="esptool.exe",
        port="COM5",
        logger=logger,
        runner=runner,
        serial_factory=factory,
        sleep_fn=lambda _: None,
    )
    assert ok is True
    assert method == "pyserial_rts_pulse"
    assert ("rts", True) in created[0].events
    assert ("rts", False) in created[0].events


def test_parse_boot_log_handles_healthy_brownout_camera_fail_and_stuck_download() -> None:
    healthy = parse_boot_log(
        "rst:0x1 (POWERON_RESET),boot:0x13 (SPI_FAST_FLASH_BOOT)\n"
        "ESP32-CAM Serial Terminal HTTP/MJPEG starting...\n"
        "Camera sensor PID: 0x2145 (PSRAM: yes)\n"
        "Connecting to Wi-Fi SSID: TestNet\n"
        "Wi-Fi connected. IP: 192.168.1.44\n"
        "Preview page: http://192.168.1.44/\n"
        "Single JPEG:  http://192.168.1.44/capture\n"
        "MJPEG stream: http://192.168.1.44:81/stream\n"
    )
    assert healthy.normal_flash_boot is True
    assert healthy.psram_found is True
    assert healthy.camera_sensor_pid == "0x2145"
    assert healthy.wifi_ip == "192.168.1.44"
    assert healthy.servers_started is True
    assert healthy.brownout_detected is False

    brownout = parse_boot_log(
        "ESP32-CAM Serial Terminal HTTP/MJPEG starting...\n"
        "Brownout detector was triggered\n"
        "rst:0xf (BROWNOUT_RESET),boot:0x13\n"
        "rst:0xf (BROWNOUT_RESET),boot:0x13\n"
        "rst:0xf (BROWNOUT_RESET),boot:0x13\n"
    )
    assert brownout.brownout_detected is True
    assert brownout.boot_loop_count >= 3

    cam_err = parse_boot_log(
        "ESP32-CAM Serial Terminal HTTP/MJPEG starting...\n"
        "Camera init failed with error 0x106\n"
    )
    assert cam_err.camera_init_error == "0x106"

    stuck = parse_boot_log("rst:0x1,boot:0x3 (DOWNLOAD_BOOT)\nwaiting for download\n")
    assert stuck.stuck_in_download is True
