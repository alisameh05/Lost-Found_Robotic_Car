"""Structured JSONL/text diagnostics, secret redaction, shared esptool runner, and exit codes."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import IntEnum
from pathlib import Path
from typing import Any

CommandRunner = Callable[[Sequence[str], dict[str, str] | None, float], subprocess.CompletedProcess[str]]


class ExitCode(IntEnum):
    """Deterministic CLI exit codes mapped to deployment failure stages."""

    SUCCESS = 0
    ENV_MISSING = 10
    PORT_NOT_FOUND_OR_AMBIGUOUS = 11
    PORT_LOCKED = 12
    COMPILE_FAILED = 13
    BOOTLOADER_BLOCKED = 14
    FLASH_OR_VERIFY_FAILED = 15
    BOOT_OR_POWER_FAULT = 16
    CAMERA_INIT_FAILED = 17
    NETWORK_OR_ENDPOINT_FAILED = 18
    SAFETY_ABORT = 19


PLACEHOLDER_VALUES = frozenset({
    "",
    "YOUR_WIFI_SSID",
    "YOUR_WIFI_PASSWORD",
    "laf-compile-only",
    "fixture-only",
})

PORT_LOCK_TOKENS = (
    "access is denied",
    "permissionerror",
    "could not open port",
    "port is busy",
    "resource busy",
    "in use",
)

DEFINE_SSID_RE = re.compile(r'(#define\s+WIFI_SSID\s+")([^"]*)(")')
DEFINE_PASS_RE = re.compile(r'(#define\s+WIFI_PASSWORD\s+")([^"]*)(")')
_DEFINE_SECRET_RE = re.compile(
    r'(#define\s+WIFI_(?:SSID|PASSWORD)\s+")([^"]*)(")',
    re.IGNORECASE,
)
_SSID_BANNER_RE = re.compile(
    r"(Connecting to Wi-Fi SSID:\s*)([^\r\n]+)",
    re.IGNORECASE,
)
_JSON_SECRET_RE = re.compile(
    r'("(?:wifi_ssid|wifi_password|ssid|password)"\s*:\s*")([^"]*)(")',
    re.IGNORECASE,
)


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


def run_with_esptool_cfg(
    cmd: Sequence[str],
    *,
    cfg_content: str | None = None,
    runner: CommandRunner = default_command_runner,
    timeout: float = 20.0,
) -> tuple[list[str], int, str]:
    """Run an esptool/upload command with optional temporary ESPTOOL_CFGFILE and timeout safety."""
    cmd_list = list(cmd)
    env = dict(os.environ)
    cfg_path: Path | None = None
    try:
        if cfg_content is not None:
            fd, raw_path = tempfile.mkstemp(prefix="esp32_esptool_", suffix=".cfg")
            cfg_path = Path(raw_path)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(cfg_content)
            env["ESPTOOL_CFGFILE"] = str(cfg_path)
        res = runner(cmd_list, env, timeout)
        combined = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
        return cmd_list, res.returncode, combined
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        err = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
        return cmd_list, 124, f"Command timed out after {timeout}s.\n{out}\n{err}".strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return cmd_list, 127, f"Subprocess execution failed: {exc}"
    finally:
        if cfg_path is not None:
            cfg_path.unlink(missing_ok=True)


def is_port_lock_message(text: str) -> bool:
    """Return True when an error string indicates a locked or access-denied serial port."""
    lower = text.lower()
    return any(token in lower for token in PORT_LOCK_TOKENS)


class SecretRedactor:
    """Tracks sensitive credentials and redacts them from logs and reports."""

    def __init__(self) -> None:
        self._passwords: set[str] = set()
        self._ssids: set[str] = set()

    def register(self, *, ssid: str | None = None, password: str | None = None) -> None:
        """Register non-placeholder Wi-Fi credentials for mandatory redaction."""
        if password and password not in PLACEHOLDER_VALUES:
            self._passwords.add(password)
        if ssid and ssid not in PLACEHOLDER_VALUES:
            self._ssids.add(ssid)

    def redact_text(self, text: str) -> str:
        """Return text with all registered secrets and credential patterns scrubbed."""
        if not text:
            return text
        cleaned = _DEFINE_SECRET_RE.sub(r"\1[REDACTED]\3", text)
        cleaned = _SSID_BANNER_RE.sub(r"\1[REDACTED_SSID]", cleaned)
        cleaned = _JSON_SECRET_RE.sub(r"\1[REDACTED]\3", cleaned)
        for secret in sorted(self._passwords, key=len, reverse=True):
            cleaned = cleaned.replace(secret, "[REDACTED]")
        for ssid in sorted(self._ssids, key=len, reverse=True):
            if len(ssid) >= 3:
                cleaned = cleaned.replace(ssid, "[REDACTED_SSID]")
        return cleaned

    def redact_value(self, value: Any) -> Any:
        """Recursively redact strings inside JSON-serializable structures."""
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, list):
            return [self.redact_value(item) for item in value]
        if isinstance(value, tuple):
            return [self.redact_value(item) for item in value]
        if isinstance(value, dict):
            return {str(k): self.redact_value(v) for k, v in value.items()}
        return value


def default_log_dir() -> Path:
    """Compute a timestamped log directory outside the Git repository."""
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%SZ")
    return base / "LostAndFound" / "esp32-cam-deploy" / "logs" / stamp


class DiagnosticLogger:
    """Writes redacted JSONL events, human-readable text logs, and raw tool logs."""

    def __init__(self, log_dir: Path, redactor: SecretRedactor | None = None) -> None:
        self.log_dir = log_dir
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.redactor = redactor or SecretRedactor()
        self.jsonl_path = self.log_dir / "events.jsonl"
        self.text_path = self.log_dir / "deploy.log"
        self.events: list[dict[str, Any]] = []

    def log(
        self,
        stage: str,
        event: str,
        message: str,
        *,
        level: str = "INFO",
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record one structured diagnostic event to JSONL and text logs."""
        entry: dict[str, Any] = {
            "timestamp_utc": datetime.now(UTC).isoformat(),
            "level": level,
            "stage": stage,
            "event": event,
            "message": self.redactor.redact_text(message),
            "details": self.redactor.redact_value(details or {}),
        }
        self.events.append(entry)
        with self.jsonl_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        line = f"[{entry['timestamp_utc']}] [{level}] [{stage}:{event}] {entry['message']}"
        with self.text_path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        return entry

    def record_troubleshooting(
        self,
        stage: str,
        hypothesis: str,
        action: str,
        result: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record an evidence-driven hypothesis/action/result troubleshooting step."""
        payload: dict[str, Any] = {
            "hypothesis": hypothesis,
            "action": action,
            "result": result,
        }
        if details:
            payload.update(details)
        return self.log(
            stage,
            "troubleshooting_step",
            f"Hypothesis: {hypothesis} | Action: {action} | Result: {result}",
            level="INFO",
            details=payload,
        )

    def write_artifact_log(self, filename: str, content: str) -> Path:
        """Persist redacted tool output (compile/esptool/boot logs) in log_dir."""
        target = self.log_dir / filename
        target.write_text(self.redactor.redact_text(content), encoding="utf-8", errors="replace")
        return target


@dataclass
class DeployReport:
    """Machine-readable summary of an execution run."""

    status: str
    exit_code: int
    classification: str
    failure_stage: str | None = None
    remediation: str | None = None
    hardware_blocked_reason: str | None = None
    log_dir: str | None = None
    discovery: dict[str, Any] = field(default_factory=dict)
    serial_diagnostics: dict[str, Any] = field(default_factory=dict)
    build: dict[str, Any] = field(default_factory=dict)
    flash: dict[str, Any] = field(default_factory=dict)
    boot: dict[str, Any] = field(default_factory=dict)
    validation: dict[str, Any] = field(default_factory=dict)
    launch_command: str | None = None

    def to_dict(self, redactor: SecretRedactor) -> dict[str, Any]:
        """Convert report to a redacted JSON-serializable dictionary."""
        raw = asdict(self)
        result: dict[str, Any] = redactor.redact_value(raw)
        return result


def write_json_report(path: Path, report: DeployReport, redactor: SecretRedactor) -> Path:
    """Write a redacted JSON summary report to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = report.to_dict(redactor)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def classify_esptool_failure(output: str, exit_code: int) -> tuple[ExitCode, str]:
    """Classify an esptool / serial upload failure into a deterministic exit code and reason."""
    lower = output.lower()
    if is_port_lock_message(lower):
        return (
            ExitCode.PORT_LOCKED,
            "Serial port access denied or held open by another process.",
        )
    if "brownout detector was triggered" in lower:
        return (
            ExitCode.BOOT_OR_POWER_FAULT,
            "ESP32 brownout detector triggered during serial/flash activity.",
        )
    if any(
        token in lower
        for token in (
            "no serial data received",
            "timed out waiting for packet header",
            "failed to connect to esp32",
            "wrong boot mode detected",
        )
    ):
        return (
            ExitCode.BOOTLOADER_BLOCKED,
            "ESP32 ROM bootloader did not respond to SYNC on UART0.",
        )
    if any(
        token in lower
        for token in (
            "verify failed",
            "verification failed",
            "mismatch",
            "md5 of file does not match",
            "packet content transfer stopped",
            "invalid head of packet",
            "serial data stream stopped",
        )
    ):
        return (
            ExitCode.FLASH_OR_VERIFY_FAILED,
            "Flash write or post-write verification failed.",
        )
    if exit_code == 0:
        return ExitCode.SUCCESS, "Succeeded."
    return (
        ExitCode.FLASH_OR_VERIFY_FAILED,
        f"esptool failed with exit code {exit_code}.",
    )
