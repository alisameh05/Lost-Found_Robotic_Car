"""Safe pyserial I/O, DTR/RTS bootloader ladder, esptool.cfg, post-reset, and boot monitor."""

from __future__ import annotations

import contextlib
import ctypes
import re
import sys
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
DcbSetter = Callable[[SerialPortLike, bool, bool], str | None]

DEFAULT_RESET_PROFILES: tuple[tuple[str, float, str], ...] = (
    ("esptool_cfg_delay_025", 0.25, "D0|R1|W0.1|D1|R0|W0.05|D0"),
    ("esptool_cfg_fast_005", 0.05, "D0|R1|W0.05|D1|R0|W0.05|D0"),
    ("esptool_cfg_r0_d1_order", 0.25, "D0|R1|W0.1|R0|D1|W0.05|D0"),
    ("esptool_cfg_prolonged_050", 0.50, "D0|R1|W0.5|D1|R0|W0.2|D0"),
    ("esptool_cfg_slow_100", 1.00, "D0|R1|W1.0|D1|R0|W0.5|D0"),
    ("esptool_cfg_ch340_both_assert", 0.25, "D1|R1|W0.1|D0|R1|W0.2|D1|R0|W0.1|D0"),
)

PYSERIAL_RESET_SEQUENCES: tuple[tuple[str, tuple[tuple[bool | None, bool | None, float], ...]], ...] = (
    ("pyserial_std_100ms", ((False, True, 0.10), (True, False, 0.05), (False, False, 0.05))),
    ("pyserial_r0_d1_order", ((False, True, 0.10), (False, False, 0.0), (True, False, 0.05), (False, False, 0.05))),
    ("pyserial_fast_50ms", ((False, True, 0.05), (True, False, 0.05), (False, False, 0.05))),
    ("pyserial_slow_500ms", ((False, True, 0.50), (True, False, 0.20), (False, False, 0.05))),
    ("pyserial_both_assert", ((True, True, 0.10), (False, True, 0.20), (True, False, 0.10), (False, False, 0.05))),
    ("pyserial_inverted", ((True, False, 0.20), (False, True, 0.10), (False, False, 0.05))),
)

WIN32_DCB_RESET_SEQUENCES: tuple[tuple[str, tuple[tuple[bool | None, bool | None, float], ...]], ...] = tuple(
    (name.replace("pyserial_", "win32_dcb_", 1), steps)
    for name, steps in PYSERIAL_RESET_SEQUENCES
)

_PID_RE = re.compile(r"Camera sensor PID:\s*(0x[0-9a-fA-F]+)")
_CAM_ERR_RE = re.compile(r"Camera init failed with error\s*(0x[0-9a-fA-F]+)")
_PSRAM_RE = re.compile(r"\(PSRAM:\s*(yes|no)\)", re.IGNORECASE)
_WIFI_IP_RE = re.compile(r"Wi-Fi connected\.\s*IP:\s*((?:\d{1,3}\.){3}\d{1,3})")
_RST_RE = re.compile(r"rst:0x[0-9a-fA-F]+")
_ROM_BOOT_RE = re.compile(r"\bboot:0x0*[13]\b", re.IGNORECASE)


@dataclass(frozen=True)
class UartSniffResult:
    """Outcome of a non-destructive UART0 passive listen."""

    opened: bool
    locked: bool
    bytes_read: int
    text: str
    error: str | None = None


@dataclass(frozen=True)
class UartLivenessCapture:
    """Captured UART0 output at a specific baud rate under a plain RTS reset pulse."""

    baudrate: int
    opened: bool
    locked: bool
    bytes_read: int
    text: str
    error: str | None = None


@dataclass(frozen=True)
class UartLivenessResult:
    """Normal-reset UART0 liveness probe outcome across 115200 and 74880 baud."""

    classification: str
    captures: dict[int, UartLivenessCapture]
    total_bytes: int
    port_locked: bool = False
    line_control_errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize liveness probe metrics for diagnostics and JSON reports."""
        return {
            "classification": self.classification,
            "total_bytes": self.total_bytes,
            "port_locked": self.port_locked,
            "line_control_errors": list(self.line_control_errors),
            "captures": {
                str(baud): {
                    "baudrate": cap.baudrate,
                    "opened": cap.opened,
                    "locked": cap.locked,
                    "bytes_read": cap.bytes_read,
                    "excerpt": cap.text[:400],
                    "error": cap.error,
                }
                for baud, cap in self.captures.items()
            },
        }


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
    liveness_probe: UartLivenessResult | None = None
    line_control_errors: list[str] = field(default_factory=list)
    reopen_glitch_detected: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize bootloader entry outcome and telemetry for JSON reports."""
        return {
            "synced": self.synced,
            "strategy_used": self.strategy_used,
            "before_mode": self.before_mode,
            "hardware_blocked": self.hardware_blocked,
            "port_locked": self.port_locked,
            "error": self.error,
            "liveness_probe": self.liveness_probe.to_dict() if self.liveness_probe else None,
            "line_control_errors": list(self.line_control_errors),
            "reopen_glitch_detected": self.reopen_glitch_detected,
            "attempts": [a.__dict__ for a in self.attempts],
        }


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
    timeout: float = 35.0,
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
    return run_with_esptool_cfg(args, cfg_content=cfg_content, runner=runner, timeout=timeout)


def apply_win32_atomic_dtr_rts(ser: SerialPortLike, dtr: bool, rts: bool) -> str | None:
    """Update DTR and RTS atomically via Win32 SetCommState (DCB.fDtrControl / DCB.fRtsControl)."""
    if sys.platform != "win32":
        return "Win32 SetCommState is only available on Windows hosts."
    handle = getattr(ser, "_port_handle", None)
    if not isinstance(handle, int) or handle <= 0:
        return "Serial port object does not expose an open Win32 _port_handle."

    import ctypes.wintypes as wt

    class _Win32DCB(ctypes.Structure):
        _fields_ = [
            ("DCBlength", wt.DWORD),
            ("BaudRate", wt.DWORD),
            ("fBinary", wt.DWORD, 1),
            ("fParity", wt.DWORD, 1),
            ("fOutxCtsFlow", wt.DWORD, 1),
            ("fOutxDsrFlow", wt.DWORD, 1),
            ("fDtrControl", wt.DWORD, 2),
            ("fDsrSensitivity", wt.DWORD, 1),
            ("fTXContinueOnXoff", wt.DWORD, 1),
            ("fOutX", wt.DWORD, 1),
            ("fInX", wt.DWORD, 1),
            ("fErrorChar", wt.DWORD, 1),
            ("fNull", wt.DWORD, 1),
            ("fRtsControl", wt.DWORD, 2),
            ("fAbortOnError", wt.DWORD, 1),
            ("fDummy2", wt.DWORD, 17),
            ("wReserved", wt.WORD),
            ("XonLim", wt.WORD),
            ("XoffLim", wt.WORD),
            ("ByteSize", wt.BYTE),
            ("Parity", wt.BYTE),
            ("StopBits", wt.BYTE),
            ("XonChar", ctypes.c_char),
            ("XoffChar", ctypes.c_char),
            ("ErrorChar", ctypes.c_char),
            ("EofChar", ctypes.c_char),
            ("EvtChar", ctypes.c_char),
            ("wReserved1", wt.WORD),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    dcb = _Win32DCB()
    dcb.DCBlength = ctypes.sizeof(_Win32DCB)
    if not kernel32.GetCommState(wt.HANDLE(handle), ctypes.byref(dcb)):
        err = ctypes.get_last_error()
        return f"GetCommState failed (WinError {err}: {ctypes.FormatError(err).strip()})"
    dcb.fDtrControl = 1 if dtr else 0
    dcb.fRtsControl = 1 if rts else 0
    if not kernel32.SetCommState(wt.HANDLE(handle), ctypes.byref(dcb)):
        err = ctypes.get_last_error()
        return f"SetCommState failed (WinError {err}: {ctypes.FormatError(err).strip()})"
    return None


def _steps_to_esptool_sequence(
    sequence: Sequence[tuple[bool | None, bool | None, float]],
) -> str:
    """Convert timed (dtr, rts, hold_s) steps into an esptool.cfg custom_reset_sequence string."""
    tokens: list[str] = []
    prev_dtr: bool | None = None
    prev_rts: bool | None = None
    for index, (dtr, rts, hold_s) in enumerate(sequence):
        is_last = index == len(sequence) - 1
        if dtr is not None and (not is_last or dtr != prev_dtr):
            tokens.append(f"D{1 if dtr else 0}")
            prev_dtr = dtr
        if rts is not None and (not is_last or rts != prev_rts):
            tokens.append(f"R{1 if rts else 0}")
            prev_rts = rts
        if hold_s > 0 and not is_last:
            tokens.append(f"W{hold_s:.2f}")
    return "|".join(tokens)


def _pulse_dtr_rts_and_listen(
    port: str,
    sequence: Sequence[tuple[bool | None, bool | None, float]],
    *,
    baudrate: int = 115200,
    listen_s: float = 0.6,
    serial_factory: SerialFactory | None = None,
    dcb_setter: DcbSetter | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> tuple[bool, bool, str, list[str]]:
    """Execute a DTR/RTS pulse sequence via pyserial or atomic Win32 SetCommState and capture UART0."""
    buf = bytearray()
    line_errors: list[str] = []
    try:
        with safe_serial_session(
            port,
            baudrate=baudrate,
            timeout=0.05,
            serial_factory=serial_factory,
            sleep_fn=sleep_fn,
        ) as ser:
            ser.reset_input_buffer()
            cur_dtr = bool(ser.dtr)
            cur_rts = bool(ser.rts)
            for dtr, rts, hold_s in sequence:
                next_dtr = cur_dtr if dtr is None else dtr
                next_rts = cur_rts if rts is None else rts
                if dcb_setter is not None:
                    err = dcb_setter(ser, next_dtr, next_rts)
                    if err:
                        line_errors.append(err)
                else:
                    if dtr is not None:
                        ser.dtr = dtr
                    if rts is not None:
                        ser.rts = rts
                cur_dtr, cur_rts = next_dtr, next_rts
                if hold_s > 0:
                    sleep_fn(hold_s)
            deadline = clock_fn() + listen_s
            while clock_fn() < deadline:
                chunk = ser.read(512)
                if chunk:
                    buf.extend(chunk)
                else:
                    sleep_fn(0.02)
    except Exception as exc:
        return False, is_port_lock_error(exc), str(exc), line_errors
    return True, False, bytes(buf).decode("utf-8", errors="replace"), line_errors


def has_rom_download_banner(text: str) -> bool:
    """Return True when captured UART0 text shows ESP32 ROM download mode."""
    lower = text.lower()
    return "waiting for download" in lower or _ROM_BOOT_RE.search(lower) is not None


def _has_normal_boot_banner(text: str) -> bool:
    lower = text.lower()
    return (
        "boot:0x13" in lower
        or "esp32-cam serial terminal" in lower
        or (_RST_RE.search(text) is not None and not has_rom_download_banner(text))
    )


def probe_uart0_liveness(
    port: str,
    *,
    bauds: Sequence[int] = (115200, 74880),
    serial_factory: SerialFactory | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> UartLivenessResult:
    """Pulse plain RTS (D0|R1|W0.1|R0) while capturing UART0 at 115200 and 74880 baud."""
    captures: dict[int, UartLivenessCapture] = {}
    errors: list[str] = []
    port_locked = False
    plain_rts_pulse: tuple[tuple[bool | None, bool | None, float], ...] = (
        (False, True, 0.10),
        (False, False, 0.05),
    )

    for baud in bauds:
        ok, locked, payload, seq_errors = _pulse_dtr_rts_and_listen(
            port,
            plain_rts_pulse,
            baudrate=baud,
            listen_s=0.8,
            serial_factory=serial_factory,
            sleep_fn=sleep_fn,
            clock_fn=clock_fn,
        )
        errors.extend(f"baud={baud}: {err}" for err in seq_errors)
        if not ok:
            if locked:
                port_locked = True
            errors.append(f"baud={baud}: {payload}")
            captures[baud] = UartLivenessCapture(
                baudrate=baud,
                opened=False,
                locked=locked,
                bytes_read=0,
                text="",
                error=payload,
            )
            continue
        captures[baud] = UartLivenessCapture(
            baudrate=baud,
            opened=True,
            locked=False,
            bytes_read=len(payload.encode("utf-8", errors="replace")),
            text=payload,
        )

    total_bytes = sum(cap.bytes_read for cap in captures.values())
    combined_text = "\n".join(cap.text for cap in captures.values() if cap.text)
    if port_locked:
        classification = "port_locked"
    elif has_rom_download_banner(combined_text):
        classification = "rom_download"
    elif _has_normal_boot_banner(combined_text):
        classification = "normal_boot"
    elif total_bytes > 0:
        classification = "unparsed_bytes"
    else:
        classification = "silent"

    return UartLivenessResult(
        classification=classification,
        captures=captures,
        total_bytes=total_bytes,
        port_locked=port_locked,
        line_control_errors=errors,
    )


def _run_banner_sequence_ladder(
    *,
    esptool_path: str,
    port: str,
    sequences: Sequence[tuple[str, tuple[tuple[bool | None, bool | None, float], ...]]],
    logger: DiagnosticLogger,
    runner: CommandRunner,
    serial_factory: SerialFactory | None,
    dcb_setter: DcbSetter | None,
    sleep_fn: Callable[[float], None],
    clock_fn: Callable[[], float],
    attempts: list[BootloaderAttempt],
    line_control_errors: list[str],
    liveness_probe: UartLivenessResult,
) -> tuple[BootloaderResult | None, bool]:
    """Run timed serial reset sequences; hand off via no-reset or in-handle esptool.cfg on reopen glitch."""
    reopen_glitch = False
    for seq_name, steps in sequences:
        ok, locked, uart_text, seq_errors = _pulse_dtr_rts_and_listen(
            port,
            steps,
            serial_factory=serial_factory,
            dcb_setter=dcb_setter,
            sleep_fn=sleep_fn,
            clock_fn=clock_fn,
        )
        line_control_errors.extend(f"{seq_name}: {err}" for err in seq_errors)
        if not ok and locked:
            return (
                BootloaderResult(
                    synced=False,
                    strategy_used=None,
                    before_mode="no-reset",
                    port_locked=True,
                    error=f"Serial port locked during {seq_name}: {uart_text}",
                    attempts=attempts,
                    liveness_probe=liveness_probe,
                    line_control_errors=line_control_errors,
                    reopen_glitch_detected=reopen_glitch,
                ),
                reopen_glitch,
            )
        banner_seen = has_rom_download_banner(uart_text)
        attempts.append(
            BootloaderAttempt(
                seq_name,
                ["win32_dcb" if dcb_setter else "pyserial", seq_name],
                0 if banner_seen else 1,
                False,
                len(uart_text),
                uart_text[:600],
            )
        )
        if not banner_seen:
            continue

        # Prefer in-handle esptool.cfg execution first so esptool does not reopen the port.
        in_handle_seq = _steps_to_esptool_sequence(steps)
        cfg_text = generate_esptool_cfg(
            reset_delay=0.25,
            connect_attempts=8,
            custom_reset_sequence=in_handle_seq,
        )
        cmd, rc, out = run_esptool_probe(
            esptool_path,
            port,
            "chip-id",
            baud=115200,
            before_mode="default-reset",
            after_mode="no-reset",
            cfg_content=cfg_text,
            runner=runner,
        )
        attempts.append(BootloaderAttempt(f"{seq_name}_in_handle_cfg", cmd, rc, rc == 0, len(out), out[:600]))
        logger.write_artifact_log(f"bootloader-{seq_name}-in-handle.log", out)
        if rc == 0:
            return (
                BootloaderResult(
                    synced=True,
                    strategy_used=f"{seq_name}_in_handle_cfg",
                    before_mode="default-reset",
                    esptool_cfg_content=cfg_text,
                    chip_info=out,
                    attempts=attempts,
                    liveness_probe=liveness_probe,
                    line_control_errors=line_control_errors,
                    reopen_glitch_detected=reopen_glitch,
                ),
                reopen_glitch,
            )

        # Fallback: verify --before no-reset survival across COM-port close/reopen handoff.
        cmd, rc, out = run_esptool_probe(
            esptool_path,
            port,
            "chip-id",
            baud=115200,
            before_mode="no-reset",
            after_mode="no-reset",
            connect_attempts=8,
            runner=runner,
        )
        attempts.append(BootloaderAttempt(f"{seq_name}_no_reset", cmd, rc, rc == 0, len(out), out[:600]))
        if rc == 0:
            return (
                BootloaderResult(
                    synced=True,
                    strategy_used=seq_name,
                    before_mode="no-reset",
                    chip_info=out,
                    attempts=attempts,
                    liveness_probe=liveness_probe,
                    line_control_errors=line_control_errors,
                    reopen_glitch_detected=reopen_glitch,
                ),
                reopen_glitch,
            )

        reopen_glitch = True
        logger.record_troubleshooting(
            "bootloader_sync",
            f"ROM download banner appeared under {seq_name}, but handoff to esptool failed.",
            f"Tried in-handle ESPTOOL_CFGFILE ({in_handle_seq}) and --before no-reset.",
            f"no-reset exited {rc}; COM-port close/reopen likely dropped download mode.",
        )
    return None, reopen_glitch


def enter_bootloader(
    *,
    esptool_path: str,
    port: str,
    logger: DiagnosticLogger,
    runner: CommandRunner = default_command_runner,
    serial_factory: SerialFactory | None = None,
    dcb_setter: DcbSetter | None = None,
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
        "Probing normal-reset UART0 liveness (115200 & 74880 baud) and trying progressive reset sequences.",
        f"default-reset exited {rc}: {reason}",
    )

    liveness_probe = probe_uart0_liveness(
        port,
        serial_factory=serial_factory,
        sleep_fn=sleep_fn,
        clock_fn=clock_fn,
    )
    line_control_errors = list(liveness_probe.line_control_errors)
    logger.log(
        "bootloader_sync",
        "uart0_liveness_probe",
        (
            f"Normal-reset UART0 liveness probe: classification={liveness_probe.classification}, "
            f"total_bytes={liveness_probe.total_bytes}"
        ),
        details=liveness_probe.to_dict(),
    )
    if liveness_probe.port_locked:
        return BootloaderResult(
            synced=False,
            strategy_used=None,
            before_mode="default-reset",
            port_locked=True,
            error="Serial port locked during UART0 liveness probe.",
            attempts=attempts,
            liveness_probe=liveness_probe,
            line_control_errors=line_control_errors,
        )

    # 2. esptool.cfg custom timing profiles (in-handle, avoids COM-port reopen)
    for profile_name, delay_s, seq in DEFAULT_RESET_PROFILES:
        cfg_text = generate_esptool_cfg(
            reset_delay=delay_s, connect_attempts=8, custom_reset_sequence=seq,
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
                liveness_probe=liveness_probe,
                line_control_errors=line_control_errors,
            )
        if classify_esptool_failure(out, rc)[0] == ExitCode.PORT_LOCKED:
            return BootloaderResult(
                synced=False,
                strategy_used=None,
                before_mode="default-reset",
                port_locked=True,
                error="Serial port locked during esptool.cfg retry.",
                attempts=attempts,
                liveness_probe=liveness_probe,
                line_control_errors=line_control_errors,
            )

    # 3. esptool --before usb-reset with extended connect attempts
    cmd, rc, out = run_esptool_probe(
        esptool_path, port, "chip-id", baud=115200, before_mode="usb-reset",
        after_mode="no-reset", connect_attempts=8, runner=runner,
    )
    attempts.append(BootloaderAttempt("esptool_usb_reset", cmd, rc, rc == 0, len(out), out[:600]))
    logger.write_artifact_log("bootloader-usb-reset.log", out)
    if rc == 0:
        return BootloaderResult(
            synced=True,
            strategy_used="esptool_usb_reset",
            before_mode="usb-reset",
            chip_info=out,
            attempts=attempts,
            liveness_probe=liveness_probe,
            line_control_errors=line_control_errors,
        )

    # 4. Direct pyserial DTR/RTS sequences + ROM download banner verification
    logger.record_troubleshooting(
        "bootloader_sync",
        "esptool.cfg and usb-reset failed; checking raw UART0 ROM banner under direct pyserial and Win32 DCB toggles.",
        "Executing timed pyserial and Win32 SetCommState DTR/RTS sequences while listening on UART0.",
        "Probing raw UART0 output.",
    )
    py_res, reopen_glitch = _run_banner_sequence_ladder(
        esptool_path=esptool_path,
        port=port,
        sequences=PYSERIAL_RESET_SEQUENCES,
        logger=logger,
        runner=runner,
        serial_factory=serial_factory,
        dcb_setter=None,
        sleep_fn=sleep_fn,
        clock_fn=clock_fn,
        attempts=attempts,
        line_control_errors=line_control_errors,
        liveness_probe=liveness_probe,
    )
    if py_res is not None:
        return py_res

    # 5. Atomic Win32 SetCommState (DCB.fDtrControl / DCB.fRtsControl) DTR/RTS sequences
    effective_dcb_setter: DcbSetter | None = dcb_setter or (
        apply_win32_atomic_dtr_rts if sys.platform == "win32" and serial_factory is None else None
    )
    if effective_dcb_setter is not None:
        dcb_res, dcb_reopen_glitch = _run_banner_sequence_ladder(
            esptool_path=esptool_path,
            port=port,
            sequences=WIN32_DCB_RESET_SEQUENCES,
            logger=logger,
            runner=runner,
            serial_factory=serial_factory,
            dcb_setter=effective_dcb_setter,
            sleep_fn=sleep_fn,
            clock_fn=clock_fn,
            attempts=attempts,
            line_control_errors=line_control_errors,
            liveness_probe=liveness_probe,
        )
        reopen_glitch = reopen_glitch or dcb_reopen_glitch
        if dcb_res is not None:
            return dcb_res

    # 6. Lower-baud (57600, 9600) + --no-stub + --trace diagnostic probes
    for probe_baud in (57600, 9600):
        strategy_name = f"esptool_{probe_baud}_no_stub_trace"
        cmd, rc, out = run_esptool_probe(
            esptool_path, port, "chip-id", baud=probe_baud, before_mode="default-reset",
            after_mode="no-reset", no_stub=True, trace=True, connect_attempts=8, runner=runner,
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
                liveness_probe=liveness_probe,
                line_control_errors=line_control_errors,
                reopen_glitch_detected=reopen_glitch,
            )

    logger.record_troubleshooting(
        "bootloader_sync",
        "All software DTR/RTS reset strategies produced 0 ROM sync bytes on an openable CH340 port.",
        "Exhausted default-reset, esptool.cfg timings, usb-reset, pyserial, Win32 SetCommState, and 57600/9600 --no-stub.",
        f"Liveness={liveness_probe.classification} ({liveness_probe.total_bytes} bytes); classified as hardware-blocked auto-reset.",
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
        liveness_probe=liveness_probe,
        line_control_errors=line_control_errors,
        reopen_glitch_detected=reopen_glitch,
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
    for marker in (
        "Failed to allocate 64 KiB JPEG buffer",
        "Failed to allocate JPEG buffer",
        "Failed to create camera mutex",
    ):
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
        wifi_connecting_seen=(
            "Connecting to Wi-Fi SSID:" in raw_text or "Connecting to Wi-Fi..." in raw_text
        ),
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
