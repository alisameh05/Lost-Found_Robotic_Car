"""Dynamic discovery of toolchain, Python/pyserial, CH340 COM ports, drivers, and locks."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SKETCH_PATH = REPO_ROOT / "firmware" / "esp32_cam_serial_terminal" / "esp32_cam_serial_terminal.ino"
CH340_VID = "1A86"
CH340_PIDS = frozenset({"7523", "7522", "5523"})
REQUIRED_CORE_LIBRARIES = ("WiFi", "esp_camera", "esp_http_server", "img_converters")
PORT_CONFLICT_PROCESS_STEMS = frozenset({
    "arduino ide",
    "serial-monitor",
    "putty",
    "ttermpro",
    "teraterm",
    "minicom",
    "esptool",
    "picocom",
    "screen",
    "coolterm",
    "realterm",
    "hterm",
})

CommandRunner = Callable[[Sequence[str], dict[str, str] | None, float], subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class ToolInfo:
    """Discovered executable and parsed version metadata."""

    path: str
    version: str | None
    supports_v5_subcommands: bool = False


@dataclass(frozen=True)
class SerialPortInfo:
    """Discovered Windows serial port enriched with CH340 and PnP state."""

    port: str
    description: str
    hwid: str
    device_id: str
    vid: str | None
    pid: str | None
    is_ch340: bool
    status: str | None
    error_code: int | None
    active: bool


@dataclass(frozen=True)
class DriverInfo:
    """Windows signed PnP driver metadata for the USB-serial adapter."""

    device_name: str | None
    driver_version: str | None
    driver_date: str | None
    provider_name: str | None
    inf_name: str | None
    is_signed: bool | None
    warning: str | None = None


@dataclass(frozen=True)
class ConflictingProcess:
    """Running process that may be holding the target COM port open."""

    pid: int | None
    name: str
    reason: str


@dataclass(frozen=True)
class DiscoveryResult:
    """Complete environment, toolchain, serial, driver, and conflict report."""

    repo_root: str
    sketch_path: str
    sketch_exists: bool
    arduino_cli: ToolInfo | None
    arduino_data_dir: str | None
    esp32_core_version: str | None
    esp32cam_fqbn_valid: bool
    required_libraries_present: dict[str, bool]
    esptool: ToolInfo | None
    python_executable: str | None
    pyserial_version: str | None
    ports: list[SerialPortInfo] = field(default_factory=list)
    selected_port: SerialPortInfo | None = None
    driver: DriverInfo | None = None
    conflicting_processes: list[ConflictingProcess] = field(default_factory=list)
    missing_components: list[str] = field(default_factory=list)
    port_issue: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize discovery state for diagnostics and JSON reports."""
        return asdict(self)


def default_command_runner(
    cmd: Sequence[str],
    env: dict[str, str] | None = None,
    timeout: float = 15.0,
) -> subprocess.CompletedProcess[str]:
    """Execute a subprocess and capture UTF-8 output safely."""
    return subprocess.run(
        list(cmd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _parse_semver_key(text: str) -> tuple[int, ...]:
    nums = [int(part) for part in re.findall(r"\d+", text)]
    return tuple(nums) if nums else (0,)


def _extract_vid_pid(text: str) -> tuple[str | None, str | None]:
    match = re.search(r"VID[_:=]([0-9A-Fa-f]{4}).*?PID[_:=]([0-9A-Fa-f]{4})", text, re.IGNORECASE)
    if not match:
        return None, None
    return match.group(1).upper(), match.group(2).upper()


def _extract_com_port(text: str) -> str | None:
    match = re.search(r"\b(COM\d+)\b", text, re.IGNORECASE)
    return match.group(1).upper() if match else None


def find_arduino_cli(runner: CommandRunner = default_command_runner) -> ToolInfo | None:
    """Locate arduino-cli dynamically and inspect its version."""
    candidates: list[Path] = []
    env_cli = os.environ.get("ARDUINO_CLI")
    if env_cli:
        candidates.append(Path(env_cli))
    which_cli = shutil.which("arduino-cli")
    if which_cli:
        candidates.append(Path(which_cli))
    local_app_data = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    program_files = Path(os.environ.get("ProgramFiles") or r"C:\Program Files")
    candidates.extend([
        program_files / "Arduino CLI" / "arduino-cli.exe",
        local_app_data / "Programs" / "Arduino CLI" / "arduino-cli.exe",
        local_app_data / "Arduino15" / "arduino-cli.exe",
    ])
    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate).lower()
        if key in seen or not candidate.is_file():
            continue
        seen.add(key)
        try:
            res = runner([str(candidate), "version"], None, 10.0)
        except (OSError, subprocess.SubprocessError):
            continue
        output = (res.stdout or "") + "\n" + (res.stderr or "")
        match = re.search(r"Version:\s*([0-9]+\.[0-9]+(?:\.[0-9]+)?)", output)
        version = match.group(1) if match else None
        return ToolInfo(path=str(candidate), version=version)
    return None


def find_arduino_data_dir(
    arduino_cli: ToolInfo | None,
    runner: CommandRunner = default_command_runner,
) -> Path | None:
    """Discover the active Arduino15 data directory."""
    env_data = os.environ.get("ARDUINO_DIRECTORIES_DATA")
    if env_data and Path(env_data).is_dir():
        return Path(env_data)
    if arduino_cli is not None:
        try:
            res = runner([arduino_cli.path, "config", "dump", "--json"], None, 10.0)
            if res.returncode == 0 and res.stdout.strip():
                cfg = json.loads(res.stdout)
                data_dir = cfg.get("directories", {}).get("data")
                if isinstance(data_dir, str) and Path(data_dir).is_dir():
                    return Path(data_dir)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    local_app_data = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    default_dir = local_app_data / "Arduino15"
    return default_dir if default_dir.is_dir() else None


def inspect_esp32_core(
    arduino_cli: ToolInfo | None,
    arduino_data_dir: Path | None,
    runner: CommandRunner = default_command_runner,
) -> tuple[str | None, bool, dict[str, bool]]:
    """Inspect installed esp32:esp32 core version, esp32cam board definition, and bundled libraries."""
    core_version: str | None = None
    env = dict(os.environ)
    if arduino_data_dir is not None:
        env["ARDUINO_DIRECTORIES_DATA"] = str(arduino_data_dir)

    if arduino_cli is not None:
        try:
            res = runner([arduino_cli.path, "core", "list", "--json"], env, 15.0)
            if res.returncode == 0 and res.stdout.strip():
                payload = json.loads(res.stdout)
                platforms = payload.get("platforms", []) if isinstance(payload, dict) else []
                for platform in platforms:
                    if isinstance(platform, dict) and platform.get("id") == "esp32:esp32":
                        ver = platform.get("installed_version")
                        if isinstance(ver, str) and ver:
                            core_version = ver
                            break
        except (OSError, ValueError, subprocess.SubprocessError):
            pass

    if core_version is None and arduino_data_dir is not None:
        hw_dir = arduino_data_dir / "packages" / "esp32" / "hardware" / "esp32"
        if hw_dir.is_dir():
            versions = sorted(
                (p.name for p in hw_dir.iterdir() if p.is_dir()),
                key=_parse_semver_key,
                reverse=True,
            )
            if versions:
                core_version = versions[0]

    fqbn_valid = False
    libs_present = {name: False for name in REQUIRED_CORE_LIBRARIES}
    if arduino_data_dir is not None and core_version is not None:
        core_root = arduino_data_dir / "packages" / "esp32" / "hardware" / "esp32" / core_version
        boards_txt = core_root / "boards.txt"
        platform_txt = core_root / "platform.txt"
        if boards_txt.is_file() and platform_txt.is_file():
            boards_content = boards_txt.read_text(encoding="utf-8", errors="replace")
            fqbn_valid = "esp32cam.name=" in boards_content
        # Core bundled libraries + SDK headers
        lib_dir = core_root / "libraries"
        libs_present["WiFi"] = (lib_dir / "WiFi").is_dir()
        sdk_include_root = (
            arduino_data_dir / "packages" / "esp32" / "tools" / "esp32-libs" / core_version / "include"
        )
        legacy_sdk_include_root = (
            arduino_data_dir / "packages" / "esp32" / "tools" / "esp32-libs" / core_version / "esp32" / "include"
        )
        libs_present["esp_camera"] = _has_header(core_root, (sdk_include_root, legacy_sdk_include_root), "esp_camera.h")
        libs_present["esp_http_server"] = _has_header(
            core_root, (sdk_include_root, legacy_sdk_include_root), "esp_http_server.h"
        )
        libs_present["img_converters"] = _has_header(
            core_root, (sdk_include_root, legacy_sdk_include_root), "img_converters.h"
        )

    return core_version, fqbn_valid, libs_present


def _has_header(core_root: Path, sdk_include_roots: Sequence[Path], header_name: str) -> bool:
    for root in (*sdk_include_roots, core_root / "tools" / "sdk" / "esp32" / "include"):
        if root.is_dir():
            for match in root.rglob(header_name):
                if match.is_file():
                    return True
    return False


def find_esptool(
    arduino_data_dir: Path | None,
    runner: CommandRunner = default_command_runner,
) -> ToolInfo | None:
    """Locate esptool.exe dynamically and inspect version & v5 CLI support."""
    candidates: list[Path] = []
    env_esptool = os.environ.get("ESPTOOL_PATH")
    if env_esptool:
        candidates.append(Path(env_esptool))
    if arduino_data_dir is not None:
        esptool_root = arduino_data_dir / "packages" / "esp32" / "tools" / "esptool_py"
        if esptool_root.is_dir():
            version_dirs = sorted(
                (p for p in esptool_root.iterdir() if p.is_dir()),
                key=lambda p: _parse_semver_key(p.name),
                reverse=True,
            )
            for ver_dir in version_dirs:
                candidates.append(ver_dir / "esptool.exe")
                candidates.append(ver_dir / "esptool")
    for name in ("esptool.exe", "esptool"):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))

    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate).lower()
        if key in seen or not candidate.is_file():
            continue
        seen.add(key)
        try:
            ver_res = runner([str(candidate), "version"], None, 10.0)
            help_res = runner([str(candidate), "--help"], None, 10.0)
        except (OSError, subprocess.SubprocessError):
            continue
        ver_text = (ver_res.stdout or "") + "\n" + (ver_res.stderr or "")
        ver_match = re.search(r"(?:esptool(?:\.py)?\s+v?|^\s*)([0-9]+\.[0-9]+(?:\.[0-9]+)?)", ver_text, re.M)
        version = ver_match.group(1) if ver_match else None
        help_text = (help_res.stdout or "") + "\n" + (help_res.stderr or "")
        supports_v5 = "write-flash" in help_text and "verify-flash" in help_text
        return ToolInfo(path=str(candidate), version=version, supports_v5_subcommands=supports_v5)
    return None


def find_python_with_pyserial(
    repo_root: Path = REPO_ROOT,
    runner: CommandRunner = default_command_runner,
) -> tuple[str | None, str | None]:
    """Find a Python interpreter capable of importing pyserial."""
    candidates: list[Path] = []
    env_py = os.environ.get("LAF_PYTHON")
    if env_py:
        candidates.append(Path(env_py))
    candidates.append(repo_root / ".local-runtime" / "venv" / "Scripts" / "python.exe")
    candidates.append(Path(sys.executable))
    which_py = shutil.which("python")
    if which_py:
        candidates.append(Path(which_py))

    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate).lower()
        if key in seen or not candidate.is_file():
            continue
        seen.add(key)
        try:
            res = runner(
                [str(candidate), "-c", "import serial; print(getattr(serial, '__version__', 'unknown'))"],
                None,
                10.0,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if res.returncode == 0:
            return str(candidate), res.stdout.strip() or "unknown"
    return None, None


def _run_powershell_json(
    ps_script: str,
    runner: CommandRunner = default_command_runner,
) -> list[dict[str, Any]]:
    """Run a read-only PowerShell query and normalize JSON output to a list of dicts."""
    shell = shutil.which("powershell.exe") or shutil.which("pwsh")
    if not shell:
        return []
    try:
        res = runner([shell, "-NoProfile", "-NonInteractive", "-Command", ps_script], None, 15.0)
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0 or not res.stdout.strip():
        return []
    try:
        parsed = json.loads(res.stdout)
    except ValueError:
        return []
    if isinstance(parsed, dict):
        return [parsed]
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    return []


def enumerate_serial_ports(
    pnp_records: list[dict[str, Any]] | None = None,
    pyserial_ports: list[tuple[str, str, str]] | None = None,
    runner: CommandRunner = default_command_runner,
) -> list[SerialPortInfo]:
    """Enumerate active/ghost Windows COM ports and identify WCH CH340 devices."""
    if pnp_records is None:
        pnp_records = _run_powershell_json(
            "Get-CimInstance Win32_PnPEntity -Filter \"PNPClass='Ports'\" | "
            "Select-Object Name, Status, DeviceID, ConfigManagerErrorCode | ConvertTo-Json -Compress",
            runner=runner,
        )

    if pyserial_ports is None:
        try:
            import serial.tools.list_ports  # type: ignore[import-untyped]

            pyserial_ports = [
                (p.device, p.description or "", p.hwid or "")
                for p in serial.tools.list_ports.comports()
            ]
        except Exception:
            pyserial_ports = []

    pnp_by_port: dict[str, dict[str, Any]] = {}
    for rec in pnp_records:
        name = str(rec.get("Name") or "")
        port = _extract_com_port(name)
        if port:
            pnp_by_port[port] = rec

    py_by_port: dict[str, tuple[str, str]] = {}
    for dev, desc, hwid in pyserial_ports:
        py_by_port[dev.upper()] = (desc, hwid)

    all_ports = sorted(set(pnp_by_port) | set(py_by_port))
    results: list[SerialPortInfo] = []
    for port in all_ports:
        pnp = pnp_by_port.get(port, {})
        desc, hwid = py_by_port.get(port, (str(pnp.get("Name") or port), str(pnp.get("DeviceID") or "")))
        device_id = str(pnp.get("DeviceID") or hwid)
        vid, pid = _extract_vid_pid(f"{device_id} {hwid}")
        is_ch340 = vid == CH340_VID and (pid in CH340_PIDS or "CH340" in desc.upper())
        status = str(pnp["Status"]) if pnp.get("Status") is not None else ("OK" if port in py_by_port else None)
        err_raw = pnp.get("ConfigManagerErrorCode")
        error_code = int(err_raw) if isinstance(err_raw, (int, float)) else None
        active = (
            (status is None or status.upper() == "OK")
            and (error_code is None or error_code == 0)
            and (port in py_by_port or bool(pnp))
        )
        results.append(
            SerialPortInfo(
                port=port,
                description=desc,
                hwid=hwid,
                device_id=device_id,
                vid=vid,
                pid=pid,
                is_ch340=is_ch340,
                status=status,
                error_code=error_code,
                active=active,
            )
        )
    return results


def select_target_port(
    ports: Sequence[SerialPortInfo],
    requested_port: str | None = None,
) -> tuple[SerialPortInfo | None, str | None]:
    """Select the target CH340 COM port or explain why selection failed."""
    active_ports = [p for p in ports if p.active]
    if requested_port:
        normalized = requested_port.strip().upper()
        for port in ports:
            if port.port.upper() == normalized:
                if not port.active:
                    return None, (
                        f"Requested port {normalized} is not active "
                        f"(Status={port.status}, ErrorCode={port.error_code})."
                    )
                return port, None
        return None, f"Requested port {normalized} was not found among connected COM ports."

    ch340_ports = [p for p in active_ports if p.is_ch340]
    if len(ch340_ports) == 1:
        return ch340_ports[0], None
    if len(ch340_ports) > 1:
        names = ", ".join(p.port for p in ch340_ports)
        return None, f"Multiple active CH340 ports found ({names}); specify -Port explicitly."

    if len(active_ports) == 1:
        return active_ports[0], None
    if len(active_ports) > 1:
        names = ", ".join(p.port for p in active_ports)
        return None, f"Multiple active COM ports found ({names}) and none identified as CH340; specify -Port."

    errored = [p for p in ports if p.error_code not in (None, 0)]
    if errored:
        details = "; ".join(f"{p.port} (ErrorCode={p.error_code})" for p in errored)
        return None, f"USB-serial driver fault detected on {details}."
    return None, "No active USB-serial COM ports detected. Check USB data cable and ESP32-CAM-MB seating."


def inspect_ch340_driver(
    driver_records: list[dict[str, Any]] | None = None,
    runner: CommandRunner = default_command_runner,
) -> DriverInfo | None:
    """Inspect signed Windows driver metadata for WCH CH340 / Ports."""
    if driver_records is None:
        driver_records = _run_powershell_json(
            "Get-CimInstance Win32_PnPSignedDriver -Filter \"DeviceClass='Ports'\" | "
            "Select-Object DeviceName, DriverVersion, DriverDate, DriverProviderName, InfName, IsSigned | "
            "ConvertTo-Json -Compress",
            runner=runner,
        )
    if not driver_records:
        return None

    chosen: dict[str, Any] | None = None
    for rec in driver_records:
        name = str(rec.get("DeviceName") or "").upper()
        provider = str(rec.get("DriverProviderName") or "").lower()
        if "CH340" in name or "CH341" in name or "wch" in provider:
            chosen = rec
            break
    if chosen is None:
        return None

    version = str(chosen.get("DriverVersion")) if chosen.get("DriverVersion") else None
    provider_name = str(chosen.get("DriverProviderName")) if chosen.get("DriverProviderName") else None
    warning: str | None = None
    if version and _parse_semver_key(version)[:2] >= (3, 8):
        warning = (
            f"WCH CH340 driver {version} on Windows 11 has known DTR/RTS timing and clone-chip quirks; "
            "if software bootloader entry fails, inspect hardware auto-reset or verify official WCH driver."
        )
    return DriverInfo(
        device_name=str(chosen.get("DeviceName")) if chosen.get("DeviceName") else None,
        driver_version=version,
        driver_date=str(chosen.get("DriverDate")) if chosen.get("DriverDate") else None,
        provider_name=provider_name,
        inf_name=str(chosen.get("InfName")) if chosen.get("InfName") else None,
        is_signed=bool(chosen["IsSigned"]) if chosen.get("IsSigned") is not None else None,
        warning=warning,
    )


def detect_conflicting_processes(
    target_port: str | None,
    process_records: list[dict[str, Any]] | None = None,
    runner: CommandRunner = default_command_runner,
) -> list[ConflictingProcess]:
    """Read-only scan for running processes likely holding a serial port open."""
    if process_records is None:
        process_records = _run_powershell_json(
            "Get-CimInstance Win32_Process | "
            "Select-Object ProcessId, Name, CommandLine | ConvertTo-Json -Compress",
            runner=runner,
        )
    current_pid = os.getpid()
    conflicts: list[ConflictingProcess] = []
    port_pattern = re.compile(rf"\b{re.escape(target_port)}\b", re.IGNORECASE) if target_port else None
    for proc in process_records:
        pid = proc.get("ProcessId")
        if pid == current_pid:
            continue
        name = str(proc.get("Name") or "")
        cmd = str(proc.get("CommandLine") or "")
        stem = Path(name).stem.lower()
        reason: str | None = None
        if port_pattern is not None and port_pattern.search(cmd):
            reason = f"Command line references {target_port.upper() if target_port else ''}"
        elif stem in PORT_CONFLICT_PROCESS_STEMS or stem.startswith("serial-monitor"):
            reason = "Known serial/IDE monitor process"
        if reason:
            conflicts.append(
                ConflictingProcess(
                    pid=int(pid) if isinstance(pid, (int, float)) else None,
                    name=name,
                    reason=reason,
                )
            )
    return conflicts


def discover_environment(
    *,
    requested_port: str | None = None,
    repo_root: Path = REPO_ROOT,
    sketch_path: Path | None = None,
    runner: CommandRunner = default_command_runner,
) -> DiscoveryResult:
    """Run full dynamic discovery of tools, Python/pyserial, CH340 COM ports, drivers, and locks."""
    resolved_sketch = sketch_path or (
        repo_root / "firmware" / "esp32_cam_serial_terminal" / "esp32_cam_serial_terminal.ino"
    )
    arduino_cli = find_arduino_cli(runner=runner)
    arduino_data = find_arduino_data_dir(arduino_cli, runner=runner)
    core_version, fqbn_valid, libs_present = inspect_esp32_core(arduino_cli, arduino_data, runner=runner)
    esptool = find_esptool(arduino_data, runner=runner)
    py_exe, pyserial_ver = find_python_with_pyserial(repo_root=repo_root, runner=runner)

    ports = enumerate_serial_ports(runner=runner)
    selected_port, port_issue = select_target_port(ports, requested_port=requested_port)
    driver = inspect_ch340_driver(runner=runner)
    conflicts = detect_conflicting_processes(selected_port.port if selected_port else requested_port, runner=runner)

    missing: list[str] = []
    if not resolved_sketch.is_file():
        missing.append(f"sketch:{resolved_sketch}")
    if arduino_cli is None:
        missing.append("arduino-cli")
    if core_version is None or not fqbn_valid:
        missing.append("esp32:esp32:esp32cam")
    else:
        for lib_name, present in libs_present.items():
            if not present:
                missing.append(f"library:{lib_name}")
    if esptool is None:
        missing.append("esptool")
    elif not esptool.supports_v5_subcommands:
        missing.append(f"esptool-v5-subcommands (found {esptool.version or 'unknown'})")
    if py_exe is None or pyserial_ver is None:
        missing.append("python-pyserial")

    return DiscoveryResult(
        repo_root=str(repo_root),
        sketch_path=str(resolved_sketch),
        sketch_exists=resolved_sketch.is_file(),
        arduino_cli=arduino_cli,
        arduino_data_dir=str(arduino_data) if arduino_data is not None else None,
        esp32_core_version=core_version,
        esp32cam_fqbn_valid=fqbn_valid,
        required_libraries_present=libs_present,
        esptool=esptool,
        python_executable=py_exe,
        pyserial_version=pyserial_ver,
        ports=ports,
        selected_port=selected_port,
        driver=driver,
        conflicting_processes=conflicts,
        missing_components=missing,
        port_issue=port_issue,
    )
