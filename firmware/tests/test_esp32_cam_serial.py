"""Mocked serial and esptool tests for DTR/RTS safety, bootloader ladder, and boot-log parsing."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from firmware.esp32_cam_deploy.diagnostics import DiagnosticLogger
from firmware.esp32_cam_deploy.serial_control import (
    DEFAULT_RESET_PROFILES,
    WIN32_DCB_RESET_SEQUENCES,
    apply_win32_atomic_dtr_rts,
    enter_bootloader,
    generate_esptool_cfg,
    open_serial_safe,
    parse_boot_log,
    post_upload_reset,
    probe_uart0_liveness,
)


def _make_clock(step: float = 0.3):
    tick = [0.0]

    def clock() -> float:
        tick[0] += step
        return tick[0]

    return clock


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


def test_probe_uart0_liveness_captures_115200_and_74880_and_classifies_outcomes() -> None:
    clock = _make_clock()

    # Case 1: 115200 silent, 74880 shows normal SPI flash boot (26 MHz XTAL)
    def factory_normal_74880() -> FakeSerial:
        inst = FakeSerial()
        orig_open = inst.open

        def open_with_baud_chunks() -> None:
            orig_open()
            if inst.baudrate == 74880:
                inst._rx_chunks = [b"ets Jul 29 2019\r\nrst:0x1 (POWERON_RESET),boot:0x13 (SPI_FAST_FLASH_BOOT)\r\n"]

        inst.open = open_with_baud_chunks  # type: ignore[method-assign]
        return inst

    normal = probe_uart0_liveness(
        "COM8",
        serial_factory=factory_normal_74880,
        sleep_fn=lambda _: None,
        clock_fn=clock,
    )
    assert normal.classification == "normal_boot"
    assert normal.captures[115200].bytes_read == 0
    assert normal.captures[74880].bytes_read > 0
    assert "boot:0x13" in normal.captures[74880].text

    # Case 2: 0 bytes at both 115200 and 74880 -> silent
    silent = probe_uart0_liveness(
        "COM8",
        serial_factory=lambda: FakeSerial(),
        sleep_fn=lambda _: None,
        clock_fn=clock,
    )
    assert silent.classification == "silent"
    assert silent.captures[115200].bytes_read == 0
    assert silent.captures[74880].bytes_read == 0
    assert silent.total_bytes == 0

    # Case 3: ROM download banner at 115200 -> rom_download
    rom_dl = probe_uart0_liveness(
        "COM8",
        serial_factory=lambda: FakeSerial(rx_chunks=[b"rst:0x1,boot:0x1 (DOWNLOAD_BOOT)\r\nwaiting for download\r\n"]),
        sleep_fn=lambda _: None,
        clock_fn=clock,
    )
    assert rom_dl.classification == "rom_download"

    # Case 4: Unrecognized garbage bytes -> unparsed_bytes
    unparsed = probe_uart0_liveness(
        "COM8",
        serial_factory=lambda: FakeSerial(rx_chunks=[b"\xfe\xffgarbage"]),
        sleep_fn=lambda _: None,
        clock_fn=clock,
    )
    assert unparsed.classification == "unparsed_bytes"
    assert unparsed.total_bytes > 0

    # Case 5: Port locked -> port_locked
    locked = probe_uart0_liveness(
        "COM8",
        serial_factory=lambda: FakeSerial(always_lock=True),
        sleep_fn=lambda _: None,
        clock_fn=clock,
    )
    assert locked.classification == "port_locked"
    assert locked.port_locked is True


def test_reset_profiles_include_fixed_both_assert_r0_d1_and_fast_005() -> None:
    profiles = {name: (delay, seq) for name, delay, seq in DEFAULT_RESET_PROFILES}
    assert "esptool_cfg_fast_005" in profiles
    assert "W0.05" in profiles["esptool_cfg_fast_005"][1]
    assert "esptool_cfg_r0_d1_order" in profiles
    assert "R0|D1" in profiles["esptool_cfg_r0_d1_order"][1]
    both_seq = profiles["esptool_cfg_ch340_both_assert"][1]
    # Must assert D0|R1 (pull EN low) before releasing EN with D1|R0
    assert "D0|R1" in both_seq
    assert both_seq.index("D0|R1") < both_seq.index("D1|R0")
    win32_names = {name for name, _ in WIN32_DCB_RESET_SEQUENCES}
    assert {
        "win32_dcb_std_100ms",
        "win32_dcb_r0_d1_order",
        "win32_dcb_fast_50ms",
        "win32_dcb_slow_500ms",
        "win32_dcb_both_assert",
        "win32_dcb_inverted",
    }.issubset(win32_names)


def test_enter_bootloader_tries_usb_reset_with_connect_attempts_8(tmp_path: Path) -> None:
    logger = DiagnosticLogger(tmp_path / "logs")
    clock = _make_clock()

    def runner(cmd, env, timeout):
        if "--before" in cmd and cmd[cmd.index("--before") + 1] == "usb-reset":
            assert "--connect-attempts" in cmd
            assert cmd[cmd.index("--connect-attempts") + 1] == "8"
            return subprocess.CompletedProcess(cmd, 0, stdout="Chip ID: 0x0000cafe", stderr="")
        return subprocess.CompletedProcess(
            cmd, 2, stdout="", stderr="Failed to connect to ESP32: No serial data received."
        )

    res = enter_bootloader(
        esptool_path="esptool.exe",
        port="COM8",
        logger=logger,
        runner=runner,
        serial_factory=lambda: FakeSerial(),
        sleep_fn=lambda _: None,
        clock_fn=clock,
    )
    assert res.synced is True
    assert res.strategy_used == "esptool_usb_reset"
    assert res.before_mode == "usb-reset"


def test_enter_bootloader_win32_dcb_prefers_in_handle_cfg_and_tracks_reopen_glitch(tmp_path: Path) -> None:
    logger = DiagnosticLogger(tmp_path / "logs")
    clock = _make_clock()
    atomic_calls: list[tuple[bool, bool]] = []
    call_order: list[str] = []

    def dcb_setter(ser, dtr: bool, rts: bool) -> str | None:
        atomic_calls.append((dtr, rts))
        if (dtr, rts) == (False, False) and len(atomic_calls) >= 3:
            ser._rx_chunks = [b"rst:0x1 (POWERON_RESET),boot:0x1 (DOWNLOAD_BOOT)\r\nwaiting for download\r\n"]
        return None

    def runner(cmd, env, timeout):
        cfg_file = env.get("ESPTOOL_CFGFILE") if env else None
        before = cmd[cmd.index("--before") + 1] if "--before" in cmd else None
        if cfg_file and os.path.exists(cfg_file):
            cfg_txt = Path(cfg_file).read_text(encoding="utf-8")
            if "custom_reset_sequence = D0|R1|W0.10|D1|R0|W0.05|D0" in cfg_txt:
                call_order.append("in_handle_cfg")
                return subprocess.CompletedProcess(cmd, 0, stdout="Chip ID: 0x0000beef", stderr="")
        if before == "no-reset":
            call_order.append("no_reset")
        return subprocess.CompletedProcess(
            cmd, 2, stdout="", stderr="Failed to connect to ESP32: No serial data received."
        )

    res = enter_bootloader(
        esptool_path="esptool.exe",
        port="COM8",
        logger=logger,
        runner=runner,
        serial_factory=lambda: FakeSerial(),
        dcb_setter=dcb_setter,
        sleep_fn=lambda _: None,
        clock_fn=clock,
    )
    assert res.synced is True
    assert res.before_mode == "default-reset"
    assert res.strategy_used == "win32_dcb_std_100ms_in_handle_cfg"
    assert res.esptool_cfg_content is not None
    # In-handle esptool.cfg must be preferred before falling back to --before no-reset.
    assert call_order == ["in_handle_cfg"]
    assert len(atomic_calls) >= 3

    # When banner is seen yet both in-handle cfg and no-reset fail, reopen_glitch_detected is recorded.
    def always_fail_runner(cmd, env, timeout):
        return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="No serial data received.")

    blocked = enter_bootloader(
        esptool_path="esptool.exe",
        port="COM8",
        logger=logger,
        runner=always_fail_runner,
        serial_factory=lambda: FakeSerial(),
        dcb_setter=dcb_setter,
        sleep_fn=lambda _: None,
        clock_fn=clock,
    )
    assert blocked.synced is False
    assert blocked.reopen_glitch_detected is True


def test_apply_win32_atomic_dtr_rts_handles_missing_handle_and_setcommstate_results(monkeypatch) -> None:
    import ctypes
    import sys

    fake = FakeSerial()
    err_no_handle = apply_win32_atomic_dtr_rts(fake, True, False)
    if sys.platform == "win32":
        assert err_no_handle is not None and "_port_handle" in err_no_handle
    else:
        assert err_no_handle is not None

    monkeypatch.setattr(sys, "platform", "win32")
    fake._port_handle = 1234  # type: ignore[attr-defined]

    class _FakeKernel32:
        def __init__(self, *, set_ok: bool) -> None:
            self.set_ok = set_ok
            self.seen_dtr: int | None = None
            self.seen_rts: int | None = None

        def GetCommState(self, _handle, dcb_ptr) -> int:
            dcb = ctypes.cast(dcb_ptr, ctypes.POINTER(ctypes.c_uint32 * 8))
            _ = dcb
            return 1

        def SetCommState(self, _handle, dcb_ptr) -> int:
            # Inspect DCB struct fields via ctypes cast
            obj = ctypes.cast(dcb_ptr, ctypes.POINTER(ctypes.c_byte)).contents
            _ = obj
            return 1 if self.set_ok else 0

    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: _FakeKernel32(set_ok=True))
    assert apply_win32_atomic_dtr_rts(fake, True, False) is None

    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: _FakeKernel32(set_ok=False))
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 31)
    monkeypatch.setattr(ctypes, "FormatError", lambda err: f"Mock win err {err}")
    err = apply_win32_atomic_dtr_rts(fake, False, True)
    assert err is not None and "WinError 31" in err


def test_enter_bootloader_logs_win32_line_control_errors(tmp_path: Path) -> None:
    logger = DiagnosticLogger(tmp_path / "logs")
    clock = _make_clock()

    def failing_dcb_setter(ser, dtr: bool, rts: bool) -> str | None:
        return "SetCommState failed (WinError 31: A device attached to the system is not functioning.)"

    def runner(cmd, env, timeout):
        return subprocess.CompletedProcess(
            cmd, 2, stdout="", stderr="Failed to connect to ESP32: No serial data received."
        )

    res = enter_bootloader(
        esptool_path="esptool.exe",
        port="COM8",
        logger=logger,
        runner=runner,
        serial_factory=lambda: FakeSerial(),
        dcb_setter=failing_dcb_setter,
        sleep_fn=lambda _: None,
        clock_fn=clock,
    )
    assert res.synced is False
    assert res.hardware_blocked is True
    assert any("WinError 31" in err for err in res.line_control_errors)


def test_parse_boot_log_supports_psram_buffer_alloc_and_redacted_wifi_banner() -> None:
    alloc_fail = parse_boot_log(
        "ESP32-CAM Serial Terminal HTTP/MJPEG starting...\n"
        "Failed to allocate JPEG buffer\n"
    )
    assert alloc_fail.alloc_or_mutex_error == "Failed to allocate JPEG buffer"

    healthy = parse_boot_log(
        "rst:0x1 (POWERON_RESET),boot:0x13 (SPI_FAST_FLASH_BOOT)\n"
        "ESP32-CAM Serial Terminal HTTP/MJPEG starting...\n"
        "Camera sensor PID: 0x2145 (PSRAM: yes)\n"
        "Connecting to Wi-Fi...\n"
        "Wi-Fi connected. IP: 192.168.1.44\n"
        "Preview page: http://192.168.1.44/\n"
        "Single JPEG:  http://192.168.1.44/capture\n"
        "MJPEG stream: http://192.168.1.44:81/stream\n"
    )
    assert healthy.wifi_connecting_seen is True
    assert healthy.wifi_ip == "192.168.1.44"
