"""Safe pyserial I/O, DTR/RTS bootloader ladder, esptool.cfg, post-reset, and boot monitor."""

from __future__ import annotations

import contextlib
import re
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol

from .diagnostics import (
    CommandRunner,
    DiagnosticLogger,
    ExitCode,
    classify_esptool_failure,
    default_command_runner,
    is_port_lock_message,
    run_with_esptool_cfg,
)


class SerialPortLike(Protocol):
    """Minimal pyserial-compatible interface for testability and safe pre-open setup."""

    port: str | None
    baudrate: int
    timeout: float | None
    dtr: bool
    rts: bool

    def open(self) -> None: ...
    def close(self) -> None: ...
    def read(self, size: int = 1) -> bytes: ...
    def reset_input_buffer(self) -> None: ...


SerialFactory = Callable[[], SerialPortLike]

DEFAULT_RESET_PROFILES: tuple[tuple[str, float, str], ...] = (
    ("esptool_cfg_delay_025", 0.25, "D0|R1|W0.1|D1|R0|W0.05|D0"),
    ("esptool_cfg_prolonged_050", 0.50, "D0|R1|W0.5|D1|R0|W0.2|D0"),
    ("esptool_cfg_slow_100", 1.00, "D0|R1|W1.0|D1|R0|W0.5|D0"),
    ("esptool_cfg_ch340_both_assert", 0.25, "D1|R1|W0.2|D1|R0|W0.1|D0"),
)

PYSERIAL_RESET_SEQUENCES: tuple[tuple[str, tuple[tuple[bool | None, bool | None, float], ...]], ...] = (
    ("pyserial_std_100ms", ((False, True, 0.10), (True, False, 0.05), (False, False, 0.05))),
    ("pyserial_slow_500ms", ((False, True, 0.50), (True, False, 0.20), (False, False, 0.05))),
    ("pyserial_both_assert", ((True, True, 0.20), (True, False, 0.10), (False, False, 0.05))),
    ("pyserial_inverted", ((True, False, 0.20), (False, True, 0.10), (False, False, 0.05))),
)

_PID_RE = re.compile(r"Camera sensor PID:\s*(0x[0-9a-fA-F]+)")
_CAM_ERR_RE = re.compile(r"Camera init failed with error\s*(0x[0-9a-fA-F]+)")
_PSRAM_RE = re.compile(r"\(PSRAM:\s*(yes|no)\)", re.IGNORECASE)
_WIFI_IP_RE = re.compile(r"Wi-Fi connected\.\s*IP:\s*((?:\d{1,3}\.){3}\d{1,3})")
_RST_RE = re.compile(r"rst:0x[0-9a-fA-F]+")


@dataclass(frozen=True)
class UartSniffResult:
    """Outcome of a non-destructive UART0 passive listen."""

    opened: bool
    locked: bool
    bytes_read: int
    text: str
    error: str | None = None


@dataclass(frozen=True)
class BootloaderAttempt:
    """Recorded evidence for one bootloader entry attempt."""

    strategy: str
    command: list[str]
    exit_code: int
    synced: bool
    uart_bytes: int
    output_excerpt: str


@dataclass(frozen=True)
class BootloaderResult:
    """Aggregate result of the progressive software bootloader ladder."""

    synced: bool
    strategy_used: str | None
    before_mode: str
    esptool_cfg_content: str | None = None
    chip_info: str | None = None
    hardware_blocked: bool = False
    port_locked: bool = False
    error: str | None = None
    attempts: list[BootloaderAttempt] = field(default_factory=list)


@dataclass(frozen=True)
class BootLogAnalysis:
    """Parsed diagnostics from the ESP32-CAM startup UART0 log."""

    raw_log: str
    normal_flash_boot: bool
    stuck_in_download: bool
    brownout_detected: bool
    watchdog_or_panic: bool
    boot_loop_count: int
    psram_found: bool | None
    camera_sensor_pid: str | None
    camera_init_error: str | None
    alloc_or_mutex_error: str | None
    wifi_connecting_seen: bool
    wifi_ip: str | None
    servers_started: bool
    server_start_failed: bool

    def to_dict(self) -> dict[str, Any]:
        """Return structured summary without raw multi-kilobyte log duplication."""
        return {
            "normal_flash_boot": self.normal_flash_boot,
            "stuck_in_download": self.stuck_in_download,
            "brownout_detected": self.brownout_detected,
            "watchdog_or_panic": self.watchdog_or_panic,
            "boot_loop_count": self.boot_loop_count,
            "psram_found": self.psram_found,
            "camera_sensor_pid": self.camera_sensor_pid,
            "camera_init_error": self.camera_init_error,
            "alloc_or_mutex_error": self.alloc_or_mutex_error,
            "wifi_connecting_seen": self.wifi_connecting_seen,
            "wifi_ip": self.wifi_ip,
            "servers_started": self.servers_started,
            "server_start_failed": self.server_start_failed,
        }

    def classify_outcome(self, *, skip_validate: bool = False) -> tuple[ExitCode, str, str] | None:
        """Return (ExitCode, stage, remediation) for a boot/camera/network fault, or None if healthy."""
        if (
            self.brownout_detected
            or self.watchdog_or_panic
            or self.boot_loop_count >= 3
            or self.stuck_in_download
            or not self.normal_flash_boot
        ):
            if self.brownout_detected:
                msg = (
                    "Brownout detector triggered during boot/Wi-Fi TX. "
                    "Power the ESP32-CAM with a dedicated >=1 A 5 V supply."
                )
            elif self.stuck_in_download:
                msg = (
                    "Chip remained in ROM download mode after flashing. "
                    "Release IO0 and press RST to enter normal flash boot."
                )
            else:
                msg = "ESP32-CAM failed to complete normal SPI flash boot (check boot-monitor.log)."
            return ExitCode.BOOT_OR_POWER_FAULT, "boot_power", msg

        if self.camera_init_error or self.alloc_or_mutex_error or self.camera_sensor_pid is None:
            detail = self.camera_init_error or self.alloc_or_mutex_error or "missing sensor PID"
            return (
                ExitCode.CAMERA_INIT_FAILED,
                "camera_init",
                f"Camera initialization failed (error={detail}). Check ribbon cable seating and PSRAM.",
            )

        if not skip_validate and (not self.wifi_ip or self.server_start_failed or not self.servers_started):
            return (
                ExitCode.NETWORK_OR_ENDPOINT_FAILED,
                "wifi_connect",
                "ESP32-CAM did not report a Wi-Fi IPv4 address and started HTTP/MJPEG servers within timeout. "
                "Verify 2.4 GHz WPA2 credentials and router reachability.",
            )
        return None


def default_serial_factory() -> SerialPortLike:
    """Create an unopened pyserial Serial object."""
    import serial  # type: ignore[import-untyped]

    ser: SerialPortLike = serial.Serial()
    return ser


def is_port_lock_error(exc: BaseException) -> bool:
    """Return True if an exception indicates the COM port is locked or access-denied."""
    return isinstance(exc, PermissionError) or is_port_lock_message(str(exc))


def open_serial_safe(
    port: str,
    *,
    baudrate: int = 115200,
    timeout: float = 0.1,
    serial_factory: SerialFactory | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> SerialPortLike:
    """Open a serial port with dtr=False and rts=False assigned BEFORE open()."""
    factory = serial_factory or default_serial_factory
    last_exc: Exception | None = None
    for attempt in range(2):
        ser = factory()
        ser.port = port
        ser.baudrate = baudrate
        ser.timeout = timeout
        ser.dtr = False
        ser.rts = False
        try:
            ser.open()
            return ser
        except Exception as exc:
            last_exc = exc
            if attempt == 0 and is_port_lock_error(exc):
                sleep_fn(1.0)
                continue
            raise
    assert last_exc is not None
    raise last_exc


@contextmanager
def safe_serial_session(
    port: str,
    *,
    baudrate: int = 115200,
    timeout: float = 0.1,
    serial_factory: SerialFactory | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Iterator[SerialPortLike]:
    """Context manager guaranteeing clean COM port release and idle DTR/RTS."""
    ser = open_serial_safe(
        port,
        baudrate=baudrate,
        timeout=timeout,
        serial_factory=serial_factory,
        sleep_fn=sleep_fn,
    )
    try:
        yield ser
    finally:
        with contextlib.suppress(Exception):
            ser.dtr = False
            ser.rts = False
        with contextlib.suppress(Exception):
            ser.close()


def sniff_uart0(
    port: str,
    *,
    baudrate: int = 115200,
    duration_s: float = 1.5,
    serial_factory: SerialFactory | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> UartSniffResult:
    """Listen passively on UART0 without asserting DTR/RTS resets."""
    buf = bytearray()
    try:
        with safe_serial_session(
            port,
            baudrate=baudrate,
            timeout=0.1,
            serial_factory=serial_factory,
            sleep_fn=sleep_fn,
        ) as ser:
            deadline = clock_fn() + duration_s
            while clock_fn() < deadline:
                chunk = ser.read(512)
                if chunk:
                    buf.extend(chunk)
                else:
                    sleep_fn(0.02)
    except Exception as exc:
        return UartSniffResult(
            opened=False,
            locked=is_port_lock_error(exc),
            bytes_read=0,
            text="",
            error=str(exc),
        )
    text = bytes(buf).decode("utf-8", errors="replace")
    return UartSniffResult(opened=True, locked=False, bytes_read=len(buf), text=text)


def generate_esptool_cfg(
    *,
    reset_delay: float = 0.5,
    connect_attempts: int = 5,
    custom_reset_sequence: str | None = None,
    custom_hard_reset_sequence: str | None = "R1|W0.1|R0",
) -> str:
    """Generate an INI-format esptool.cfg string for ESPTOOL_CFGFILE."""
    lines = [
        "[esptool]",
        f"reset_delay = {reset_delay:.2f}",
        f"connect_attempts = {connect_attempts}",
    ]
    if custom_reset_sequence:
        lines.append(f"custom_reset_sequence = {custom_reset_sequence}")
    if custom_hard_reset_sequence:
        lines.append(f"custom_hard_reset_sequence = {custom_hard_reset_sequence}")
    return "\n".join(lines) + "\n"


def run_esptool_probe(
    esptool_path: str,
    port: str,
    subcommand: str = "chip-id",
    *,
    baud: int = 115200,
    before_mode: str = "default-reset",
    after_mode: str = "no-reset",
    no_stub: bool = False,
    trace: bool = False,
    connect_attempts: int | None = None,
    cfg_content: str | None = None,
    runner: CommandRunner = default_command_runner,
) -> tuple[list[str], int, str]:
    """Run a non-destructive esptool probe (chip-id, read-mac, flash-id, or run)."""
    args: list[str] = [
        esptool_path,
        "--chip",
        "esp32",
        "--port",
        port,
        "--baud",
        str(baud),
        "--before",
        before_mode,
        "--after",
        after_mode,
    ]
    if no_stub:
        args.append("--no-stub")
    if trace:
        args.append("--trace")
    if connect_attempts is not None:
        args.extend(["--connect-attempts", str(connect_attempts)])
    args.append(subcommand)
    return run_with_esptool_cfg(args, cfg_content=cfg_content, runner=runner, timeout=20.0)


def _pulse_dtr_rts_and_listen(
    port: str,
    sequence: Sequence[tuple[bool | None, bool | None, float]],
    *,
    listen_s: float = 0.6,
    serial_factory: SerialFactory | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> tuple[bool, bool, str]:
    """Execute a DTR/RTS pulse sequence via pyserial and capture UART0 response."""
    buf = bytearray()
    try:
        with safe_serial_session(
            port,
            baudrate=115200,
            timeout=0.05,
            serial_factory=serial_factory,
            sleep_fn=sleep_fn,
        ) as ser:
            ser.reset_input_buffer()
            for dtr, rts, hold_s in sequence:
                if dtr is not None:
                    ser.dtr = dtr
                if rts is not None:
                    ser.rts = rts
                sleep_fn(hold_s)
            deadline = clock_fn() + listen_s
            while clock_fn() < deadline:
                chunk = ser.read(512)
                if chunk:
                    buf.extend(chunk)
                else:
                    sleep_fn(0.02)
    except Exception as exc:
        return False, is_port_lock_error(exc), str(exc)
    return True, False, bytes(buf).decode("utf-8", errors="replace")


def has_rom_download_banner(text: str) -> bool:
    """Return True when captured UART0 text shows ESP32 ROM download mode."""
    lower = text.lower()
    return "waiting for download" in lower or "boot:0x1" in lower or "boot:0x3" in lower


def enter_bootloader(
    *,
    esptool_path: str,
    port: str,
    logger: DiagnosticLogger,
    runner: CommandRunner = default_command_runner,
    serial_factory: SerialFactory | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> BootloaderResult:
    """Execute the bounded software bootloader entry ladder before declaring hardware block."""
    attempts: list[BootloaderAttempt] = []

    # 1. Native esptool default-reset
    cmd, rc, out = run_esptool_probe(
        esptool_path, port, "chip-id", baud=115200, before_mode="default-reset",
        after_mode="no-reset", connect_attempts=4, runner=runner,
    )
    attempts.append(BootloaderAttempt("esptool_default_reset", cmd, rc, rc == 0, len(out), out[:600]))
    logger.write_artifact_log("bootloader-default-reset.log", out)
    if rc == 0:
        logger.record_troubleshooting(
            "bootloader_sync",
            "Standard CH340 DTR/RTS auto-reset works at 115200 baud.",
            "Ran esptool --before default-reset chip-id.",
            "Bootloader synced.",
        )
        return BootloaderResult(
            synced=True,
            strategy_used="esptool_default_reset",
            before_mode="default-reset",
            chip_info=out,
            attempts=attempts,
        )

    code, reason = classify_esptool_failure(out, rc)
    if code == ExitCode.PORT_LOCKED:
        return BootloaderResult(
            synced=False, strategy_used=None, before_mode="default-reset",
            port_locked=True, error=reason, attempts=attempts,
        )

    logger.record_troubleshooting(
        "bootloader_sync",
        "Default esptool reset failed; EN RC capacitor or CH340 driver timing may require slower DTR/RTS delays.",
        "Trying progressive esptool.cfg custom_reset_sequence profiles.",
        f"default-reset exited {rc}: {reason}",
    )

    # 2. esptool.cfg custom timing profiles
    for profile_name, delay_s, seq in DEFAULT_RESET_PROFILES:
        cfg_text = generate_esptool_cfg(
            reset_delay=delay_s, connect_attempts=4, custom_reset_sequence=seq,
        )
        cmd, rc, out = run_esptool_probe(
            esptool_path, port, "chip-id", baud=115200, before_mode="default-reset",
            after_mode="no-reset", cfg_content=cfg_text, runner=runner,
        )
        attempts.append(BootloaderAttempt(profile_name, cmd, rc, rc == 0, len(out), out[:600]))
        logger.write_artifact_log(f"bootloader-{profile_name}.log", out)
        if rc == 0:
            logger.record_troubleshooting(
                "bootloader_sync",
                f"Custom reset profile {profile_name} matches hardware EN/IO0 RC window.",
                f"Ran esptool with ESPTOOL_CFGFILE ({seq}).",
                "Bootloader synced.",
            )
            return BootloaderResult(
                synced=True,
                strategy_used=profile_name,
                before_mode="default-reset",
                esptool_cfg_content=cfg_text,
                chip_info=out,
                attempts=attempts,
            )
        if classify_esptool_failure(out, rc)[0] == ExitCode.PORT_LOCKED:
            return BootloaderResult(
                synced=False, strategy_used=None, before_mode="default-reset",
                port_locked=True, error="Serial port locked during esptool.cfg retry.", attempts=attempts,
            )

    # 3. Direct pyserial DTR/RTS sequences + ROM download banner verification
    logger.record_troubleshooting(
        "bootloader_sync",
        "esptool.cfg sequences failed; checking raw UART0 ROM banner under direct pyserial DTR/RTS toggles.",
        "Executing timed pyserial DTR/RTS sequences while listening on UART0.",
        "Probing raw UART0 output.",
    )
    for seq_name, steps in PYSERIAL_RESET_SEQUENCES:
        ok, locked, uart_text = _pulse_dtr_rts_and_listen(
            port, steps, serial_factory=serial_factory, sleep_fn=sleep_fn, clock_fn=clock_fn,
        )
        if not ok and locked:
            return BootloaderResult(
                synced=False, strategy_used=None, before_mode="no-reset",
                port_locked=True, error=f"Serial port locked during {seq_name}: {uart_text}", attempts=attempts,
            )
        banner_seen = has_rom_download_banner(uart_text)
        attempts.append(
            BootloaderAttempt(seq_name, ["pyserial", seq_name], 0 if banner_seen else 1, False, len(uart_text), uart_text[:600])
        )
        if banner_seen:
            cmd, rc, out = run_esptool_probe(
                esptool_path, port, "chip-id", baud=115200, before_mode="no-reset",
                after_mode="no-reset", connect_attempts=4, runner=runner,
            )
            attempts.append(BootloaderAttempt(f"{seq_name}_no_reset", cmd, rc, rc == 0, len(out), out[:600]))
            if rc == 0:
                return BootloaderResult(
                    synced=True,
                    strategy_used=seq_name,
                    before_mode="no-reset",
                    chip_info=out,
                    attempts=attempts,
                )

    # 4. Lower-baud (57600, 9600) + --no-stub + --trace diagnostic probes
    for probe_baud in (57600, 9600):
        strategy_name = f"esptool_{probe_baud}_no_stub_trace"
        cmd, rc, out = run_esptool_probe(
            esptool_path, port, "chip-id", baud=probe_baud, before_mode="default-reset",
            after_mode="no-reset", no_stub=True, trace=True, connect_attempts=3, runner=runner,
        )
        attempts.append(BootloaderAttempt(strategy_name, cmd, rc, rc == 0, len(out), out[:600]))
        logger.write_artifact_log(f"bootloader-trace-{probe_baud}.log", out)
        if rc == 0:
            return BootloaderResult(
                synced=True,
                strategy_used=strategy_name,
                before_mode="default-reset",
                chip_info=out,
                attempts=attempts,
            )

    logger.record_troubleshooting(
        "bootloader_sync",
        "All software DTR/RTS reset strategies produced 0 ROM sync bytes on an openable CH340 port.",
        "Exhausted default-reset, esptool.cfg timings, pyserial DTR/RTS pulses, and 57600/9600 --no-stub.",
        "Classified as hardware-blocked auto-reset (GND/R tied to GND, missing auto-reset transistors, or CH340 DTR/RTS isolation).",
    )
    return BootloaderResult(
        synced=False,
        strategy_used=None,
        before_mode="no-reset",
        hardware_blocked=True,
        error=(
            "All software bootloader entry strategies failed with no UART0 ROM response. "
            "Hardware likely lacks an auto-reset path from CH340 DTR/RTS to ESP32 EN/IO0."
        ),
        attempts=attempts,
    )


def wait_for_manual_bootloader(
    *,
    esptool_path: str,
    port: str,
    logger: DiagnosticLogger,
    timeout_s: float = 30.0,
    runner: CommandRunner = default_command_runner,
    serial_factory: SerialFactory | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    prompt_fn: Callable[[str], None] = print,
) -> BootloaderResult:
    """Wait for operator to perform minimal IO0+RST manual bootloader entry."""
    prompt_fn(
        "\n[MANUAL FALLBACK] Hold IO0 (or BOOT) LOW, tap RST on the ESP32-CAM, then release IO0...\n"
        f"Waiting up to {int(timeout_s)}s for ROM download mode on {port}..."
    )
    logger.log("bootloader_sync", "manual_fallback_wait", f"Waiting up to {timeout_s}s for manual IO0+RST.")
    deadline = clock_fn() + timeout_s
    captured = bytearray()
    try:
        with safe_serial_session(
            port, baudrate=115200, timeout=0.1, serial_factory=serial_factory, sleep_fn=sleep_fn,
        ) as ser:
            while clock_fn() < deadline:
                chunk = ser.read(512)
                if chunk:
                    captured.extend(chunk)
                    if has_rom_download_banner(bytes(captured).decode("utf-8", errors="replace")):
                        break
                else:
                    sleep_fn(0.05)
    except Exception as exc:
        return BootloaderResult(
            synced=False, strategy_used=None, before_mode="no-reset",
            port_locked=is_port_lock_error(exc), error=str(exc),
        )

    cmd, rc, out = run_esptool_probe(
        esptool_path, port, "chip-id", baud=115200, before_mode="no-reset",
        after_mode="no-reset", connect_attempts=5, runner=runner,
    )
    logger.write_artifact_log("bootloader-manual-fallback.log", out)
    if rc == 0:
        return BootloaderResult(
            synced=True,
            strategy_used="manual_bootloader_fallback",
            before_mode="no-reset",
            chip_info=out,
            attempts=[BootloaderAttempt("manual_bootloader_fallback", cmd, rc, True, len(captured), out[:600])],
        )
    return BootloaderResult(
        synced=False,
        strategy_used=None,
        before_mode="no-reset",
        hardware_blocked=True,
        error="Manual bootloader entry did not yield an esptool sync within timeout.",
        attempts=[BootloaderAttempt("manual_bootloader_fallback", cmd, rc, False, len(captured), out[:600])],
    )


def post_upload_reset(
    *,
    esptool_path: str,
    port: str,
    logger: DiagnosticLogger,
    cfg_content: str | None = None,
    runner: CommandRunner = default_command_runner,
    serial_factory: SerialFactory | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    """Reset ESP32-CAM out of download mode into normal SPI flash boot."""
    _, rc, out = run_esptool_probe(
        esptool_path, port, "run", baud=115200, before_mode="no-reset",
        after_mode="hard-reset", connect_attempts=2, cfg_content=cfg_content, runner=runner,
    )
    logger.write_artifact_log("post-upload-reset.log", out)
    if rc == 0:
        return True, "esptool_run_hard_reset"

    try:
        with safe_serial_session(
            port, baudrate=115200, timeout=0.1, serial_factory=serial_factory, sleep_fn=sleep_fn,
        ) as ser:
            ser.dtr = False
            ser.rts = True
            sleep_fn(0.12)
            ser.rts = False
        return True, "pyserial_rts_pulse"
    except Exception as exc:
        logger.log("post_reset", "reset_failed", f"Post-upload reset failed: {exc}", level="WARNING")
        return False, f"reset_failed: {exc}"


def parse_boot_log(raw_text: str) -> BootLogAnalysis:
    """Parse ESP32-CAM UART0 boot log for boot mode, PSRAM, GC2145, errors, and Wi-Fi IP."""
    app_banners = len(re.findall(r"ESP32-CAM Serial Terminal HTTP/MJPEG starting", raw_text))
    rst_banners = len(_RST_RE.findall(raw_text))
    boot_loop_count = max(app_banners, rst_banners)
    normal_flash_boot = "boot:0x13" in raw_text or app_banners > 0
    stuck_in_download = "waiting for download" in raw_text.lower() and app_banners == 0
    brownout_detected = "brownout detector was triggered" in raw_text.lower()
    watchdog_or_panic = any(
        marker in raw_text.lower()
        for marker in (
            "task watchdog got triggered",
            "interrupt wdt timeout",
            "guru meditation error",
        )
    )
    psram_match = _PSRAM_RE.search(raw_text)
    psram_found: bool | None = None
    if psram_match:
        psram_found = psram_match.group(1).lower() == "yes"

    pid_match = _PID_RE.search(raw_text)
    err_match = _CAM_ERR_RE.search(raw_text)
    alloc_err: str | None = None
    for marker in ("Failed to allocate 64 KiB JPEG buffer", "Failed to create camera mutex"):
        if marker in raw_text:
            alloc_err = marker
            break

    ip_match = _WIFI_IP_RE.search(raw_text)
    servers_started = all(
        token in raw_text for token in ("Preview page:", "Single JPEG:", "MJPEG stream:")
    )
    server_start_failed = "Failed to start HTTP camera servers" in raw_text

    return BootLogAnalysis(
        raw_log=raw_text,
        normal_flash_boot=normal_flash_boot,
        stuck_in_download=stuck_in_download,
        brownout_detected=brownout_detected,
        watchdog_or_panic=watchdog_or_panic,
        boot_loop_count=boot_loop_count,
        psram_found=psram_found,
        camera_sensor_pid=pid_match.group(1).lower() if pid_match else None,
        camera_init_error=err_match.group(1).lower() if err_match else None,
        alloc_or_mutex_error=alloc_err,
        wifi_connecting_seen="Connecting to Wi-Fi SSID:" in raw_text,
        wifi_ip=ip_match.group(1) if ip_match else None,
        servers_started=servers_started,
        server_start_failed=server_start_failed,
    )


def monitor_boot_log(
    *,
    port: str,
    logger: DiagnosticLogger,
    timeout_s: float = 25.0,
    serial_factory: SerialFactory | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    pulse_rts_on_open: bool = False,
) -> tuple[bool, BootLogAnalysis]:
    """Capture 115200 baud UART0 boot log safely and parse startup health."""
    buf = bytearray()
    try:
        with safe_serial_session(
            port,
            baudrate=115200,
            timeout=0.1,
            serial_factory=serial_factory,
            sleep_fn=sleep_fn,
        ) as ser:
            if pulse_rts_on_open:
                ser.rts = True
                sleep_fn(0.12)
                ser.rts = False
            deadline = clock_fn() + timeout_s
            while clock_fn() < deadline:
                chunk = ser.read(1024)
                if chunk:
                    buf.extend(chunk)
                    current = bytes(buf).decode("utf-8", errors="replace")
                    analysis = parse_boot_log(current)
                    if analysis.wifi_ip and analysis.servers_started:
                        break
                    if analysis.boot_loop_count >= 3 or analysis.brownout_detected or analysis.watchdog_or_panic:
                        break
                    if analysis.camera_init_error or analysis.alloc_or_mutex_error or analysis.server_start_failed:
                        sleep_fn(0.2)
                        tail = ser.read(512)
                        if tail:
                            buf.extend(tail)
                        break
                else:
                    sleep_fn(0.05)
    except Exception as exc:
        raw = bytes(buf).decode("utf-8", errors="replace")
        logger.log("boot_monitor", "serial_error", f"Boot monitor serial error: {exc}", level="ERROR")
        return False, parse_boot_log(raw)

    raw_text = bytes(buf).decode("utf-8", errors="replace")
    logger.write_artifact_log("boot-monitor.log", raw_text)
    analysis = parse_boot_log(raw_text)
    logger.log("boot_monitor", "parsed", "Parsed ESP32-CAM startup log.", details=analysis.to_dict())
    return True, analysis
