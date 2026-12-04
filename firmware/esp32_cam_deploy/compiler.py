"""Credential-safe external staging, arduino-cli compilation, and flash_args parsing."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

from .diagnostics import (
    DEFINE_PASS_RE,
    DEFINE_SSID_RE,
    PLACEHOLDER_VALUES,
    CommandRunner,
    DiagnosticLogger,
    SecretRedactor,
    default_command_runner,
)
from .discovery import REPO_ROOT

TARGET_FQBN = "esp32:esp32:esp32cam"
DEFAULT_MAX_APP_BYTES = 3145728

REQUIRED_AI_THINKER_PINS: dict[str, str] = {
    "PWDN_GPIO_NUM": "32",
    "RESET_GPIO_NUM": "-1",
    "XCLK_GPIO_NUM": "0",
    "SIOD_GPIO_NUM": "26",
    "SIOC_GPIO_NUM": "27",
    "Y9_GPIO_NUM": "35",
    "Y8_GPIO_NUM": "34",
    "Y7_GPIO_NUM": "39",
    "Y6_GPIO_NUM": "36",
    "Y5_GPIO_NUM": "21",
    "Y4_GPIO_NUM": "19",
    "Y3_GPIO_NUM": "18",
    "Y2_GPIO_NUM": "5",
    "VSYNC_GPIO_NUM": "25",
    "HREF_GPIO_NUM": "23",
    "PCLK_GPIO_NUM": "22",
    "LED_GPIO_NUM": "4",
}


class CompileError(ValueError):
    """Raised when credential staging, board validation, compilation, or flash_args fails."""


class UnsafePathError(CompileError):
    """Raised when a secret config or build path sits inside the Git repository."""


@dataclass(frozen=True)
class WifiCredentials:
    """Resolved Wi-Fi credentials and their non-secret source label."""

    ssid: str
    password: str
    source: str
    is_placeholder: bool


@dataclass(frozen=True)
class FlashSegment:
    """One verified flash segment extracted from arduino-cli flash_args."""

    offset: str
    path: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class BuildArtifact:
    """Verified build output and parsed flash_args manifest."""

    fqbn: str
    build_path: str
    flash_mode: str
    flash_freq: str
    flash_size: str
    max_app_bytes: int
    app_size_bytes: int
    app_sha256: str
    psram_enabled: bool
    pins_verified: bool
    credential_source: str
    segments: list[FlashSegment] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize build artifact summary (never containing secrets)."""
        return asdict(self)


def _c_string_literal(value: str) -> str:
    """Encode a UTF-8 string safely for a C #define string literal."""
    encoded: list[str] = []
    for ch in value:
        if ch == "\\":
            encoded.append("\\\\")
        elif ch == '"':
            encoded.append('\\"')
        elif ch == "\n":
            encoded.append("\\n")
        elif ch == "\r":
            encoded.append("\\r")
        elif ord(ch) < 32 or ord(ch) == 127:
            raise CompileError("Wi-Fi credential contains unsupported control characters.")
        else:
            encoded.append(ch)
    return "".join(encoded)


def _extract_credentials_from_sketch(sketch_text: str) -> tuple[str | None, str | None]:
    ssid_match = DEFINE_SSID_RE.search(sketch_text)
    pass_match = DEFINE_PASS_RE.search(sketch_text)
    return (
        ssid_match.group(2) if ssid_match else None,
        pass_match.group(2) if pass_match else None,
    )


def resolve_credentials(
    *,
    sketch_path: Path,
    wifi_ssid: str | None = None,
    wifi_password: str | None = None,
    wifi_config_path: Path | None = None,
    require_real_credentials: bool = True,
    repo_root: Path = REPO_ROOT,
    redactor: SecretRedactor | None = None,
) -> WifiCredentials:
    """Resolve Wi-Fi credentials safely from CLI, external config, env vars, or local sketch."""
    cli_ssid = wifi_ssid if wifi_ssid is not None else os.environ.get("LAF_ESP32_CLI_WIFI_SSID")
    cli_pass = wifi_password if wifi_password is not None else os.environ.get("LAF_ESP32_CLI_WIFI_PASSWORD")
    if (cli_ssid is None) ^ (cli_pass is None):
        raise CompileError("Provide both -WifiSsid and -WifiPassword together.")

    resolved_ssid: str | None = None
    resolved_password: str | None = None
    source = "none"

    if cli_ssid is not None and cli_pass is not None:
        resolved_ssid, resolved_password, source = cli_ssid, cli_pass, "cli"
    elif wifi_config_path is not None:
        cfg_resolved = wifi_config_path.resolve()
        if cfg_resolved.is_relative_to(repo_root.resolve()):
            raise UnsafePathError("Keep -WifiConfigPath outside the Git repository.")
        if not cfg_resolved.is_file():
            raise CompileError(f"Wi-Fi config file not found: {cfg_resolved}")
        data = json.loads(cfg_resolved.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("ssid"), str) or not isinstance(data.get("password"), str):
            raise CompileError("Wi-Fi config JSON must contain string 'ssid' and 'password' fields.")
        resolved_ssid, resolved_password, source = data["ssid"], data["password"], "wifi_config_file"
    else:
        env_ssid = os.environ.get("LAF_ESP32_WIFI_SSID")
        env_pass = os.environ.get("LAF_ESP32_WIFI_PASSWORD")
        if env_ssid and env_pass:
            resolved_ssid, resolved_password, source = env_ssid, env_pass, "environment"
        else:
            sketch_text = sketch_path.read_text(encoding="utf-8")
            s_ssid, s_pass = _extract_credentials_from_sketch(sketch_text)
            if s_ssid is not None and s_pass is not None:
                resolved_ssid, resolved_password, source = s_ssid, s_pass, "local_sketch"

    if resolved_ssid is None or resolved_password is None:
        if require_real_credentials:
            raise CompileError("No Wi-Fi credentials found. Supply -WifiSsid/-WifiPassword, env vars, or -WifiConfigPath.")
        resolved_ssid, resolved_password, source = "laf-compile-only", "fixture-only", "compile_only_placeholder"

    is_placeholder = resolved_ssid in PLACEHOLDER_VALUES or resolved_password in PLACEHOLDER_VALUES
    if require_real_credentials and is_placeholder:
        raise CompileError(
            "Placeholder Wi-Fi credentials detected; supply real credentials when network validation is enabled."
        )

    if redactor is not None:
        redactor.register(ssid=resolved_ssid, password=resolved_password)

    return WifiCredentials(
        ssid=resolved_ssid,
        password=resolved_password,
        source=source,
        is_placeholder=is_placeholder,
    )


def verify_ai_thinker_pins(sketch_text: str) -> bool:
    """Verify AI Thinker ESP32-CAM GPIO pin macros are intact in the sketch."""
    for macro, expected in REQUIRED_AI_THINKER_PINS.items():
        pattern = re.compile(rf"^\s*#define\s+{re.escape(macro)}\s+{re.escape(expected)}\b", re.M)
        if not pattern.search(sketch_text):
            return False
    return True


def inspect_board_options(arduino_data_dir: Path | None, core_version: str | None) -> tuple[int, bool]:
    """Validate esp32cam flash size, huge_app partitions, maximum_size, and -DBOARD_HAS_PSRAM."""
    if arduino_data_dir is None or core_version is None:
        return DEFAULT_MAX_APP_BYTES, True
    boards_txt = arduino_data_dir / "packages" / "esp32" / "hardware" / "esp32" / core_version / "boards.txt"
    if not boards_txt.is_file():
        return DEFAULT_MAX_APP_BYTES, True
    content = boards_txt.read_text(encoding="utf-8", errors="replace")

    flash_size_match = re.search(r"^esp32cam\.build\.flash_size=(.+)$", content, re.M)
    if flash_size_match and flash_size_match.group(1).strip() != "4MB":
        raise CompileError(f"Unexpected esp32cam flash_size: {flash_size_match.group(1).strip()}")

    part_match = re.search(r"^esp32cam\.build\.partitions=(.+)$", content, re.M)
    if part_match and part_match.group(1).strip() != "huge_app":
        raise CompileError(f"Unexpected esp32cam partition scheme: {part_match.group(1).strip()}")

    max_match = re.search(r"^esp32cam\.upload\.maximum_size=(\d+)", content, re.M)
    max_size = int(max_match.group(1)) if max_match else DEFAULT_MAX_APP_BYTES
    defines_match = re.search(r"^esp32cam\.build\.defines=(.+)$", content, re.M)
    psram_enabled = bool(defines_match and "-DBOARD_HAS_PSRAM" in defines_match.group(1))
    return max_size, psram_enabled


def parse_flash_args(
    flash_args_path: Path,
    build_path: Path,
    *,
    max_app_bytes: int = DEFAULT_MAX_APP_BYTES,
) -> tuple[str, str, str, list[FlashSegment]]:
    """Parse arduino-cli flash_args into flash mode/freq/size and verified binary segments."""
    if not flash_args_path.is_file():
        raise CompileError(f"Generated flash_args not found: {flash_args_path}")
    raw = flash_args_path.read_text(encoding="utf-8").strip()
    tokens = shlex.split(raw, posix=False)
    flash_mode = "qio"
    flash_freq = "80m"
    flash_size = "4MB"
    segments: list[FlashSegment] = []

    idx = 0
    while idx < len(tokens):
        tok = tokens[idx].strip('"')
        if tok in ("--flash_mode", "--flash-mode") and idx + 1 < len(tokens):
            flash_mode = tokens[idx + 1].strip('"')
            idx += 2
        elif tok in ("--flash_freq", "--flash-freq") and idx + 1 < len(tokens):
            flash_freq = tokens[idx + 1].strip('"')
            idx += 2
        elif tok in ("--flash_size", "--flash-size") and idx + 1 < len(tokens):
            flash_size = tokens[idx + 1].strip('"')
            idx += 2
        elif re.fullmatch(r"0x[0-9a-fA-F]+", tok) and idx + 1 < len(tokens):
            raw_file = tokens[idx + 1].strip('"')
            candidate = Path(raw_file)
            if not candidate.is_absolute():
                candidate = (build_path / candidate).resolve()
            if not candidate.is_file():
                raise CompileError(f"Flash segment binary missing for offset {tok}: {candidate}")
            payload = candidate.read_bytes()
            segments.append(
                FlashSegment(
                    offset=tok.lower(),
                    path=str(candidate),
                    size_bytes=len(payload),
                    sha256=sha256(payload).hexdigest(),
                )
            )
            idx += 2
        else:
            idx += 1

    if flash_mode not in ("qio", "dio") or flash_freq not in ("80m", "40m") or flash_size != "4MB":
        raise CompileError(
            f"Unsupported flash configuration in flash_args: mode={flash_mode}, freq={flash_freq}, size={flash_size}."
        )
    if not segments:
        raise CompileError("flash_args did not contain any address/binary pairs.")

    app_segments = [seg for seg in segments if seg.offset == "0x10000"]
    if not app_segments:
        raise CompileError("flash_args is missing application segment at offset 0x10000.")
    if app_segments[0].size_bytes > max_app_bytes:
        raise CompileError(
            f"Compiled application size {app_segments[0].size_bytes} exceeds max {max_app_bytes} bytes."
        )
    return flash_mode, flash_freq, flash_size, segments


def default_build_root() -> Path:
    """Return a protected build root outside Git under LOCALAPPDATA."""
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%SZ")
    root = base / "LostAndFound" / "esp32-cam-deploy" / "builds"
    root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f"build-{stamp}-", dir=str(root)))


def compile_sketch(
    *,
    arduino_cli_path: str,
    sketch_path: Path,
    credentials: WifiCredentials,
    logger: DiagnosticLogger,
    arduino_data_dir: Path | None = None,
    core_version: str | None = None,
    build_root: Path | None = None,
    repo_root: Path = REPO_ROOT,
    runner: CommandRunner = default_command_runner,
) -> BuildArtifact:
    """Stage sketch outside Git with injected credentials, compile for esp32cam, and parse flash_args."""
    if not sketch_path.is_file():
        raise CompileError(f"Sketch not found: {sketch_path}")

    raw_sketch = sketch_path.read_text(encoding="utf-8")
    pins_ok = verify_ai_thinker_pins(raw_sketch)
    if not pins_ok:
        raise CompileError("AI Thinker GPIO pin definitions failed verification in target sketch.")

    max_app_bytes, psram_enabled = inspect_board_options(arduino_data_dir, core_version)
    if not psram_enabled:
        raise CompileError("Board definition esp32:esp32:esp32cam is missing -DBOARD_HAS_PSRAM.")

    work_dir = (build_root or default_build_root()).resolve()
    if work_dir.is_relative_to(repo_root.resolve()):
        raise UnsafePathError("Build and credential staging directory must reside outside the Git repository.")
    work_dir.mkdir(parents=True, exist_ok=True)

    staged_sketch_dir = work_dir / "staged_sketch" / "esp32_cam_serial_terminal"
    build_output_dir = work_dir / "build"
    build_output_dir.mkdir(parents=True, exist_ok=True)

    staged_content = DEFINE_SSID_RE.sub(
        lambda m: f"{m.group(1)}{_c_string_literal(credentials.ssid)}{m.group(3)}",
        raw_sketch,
        count=1,
    )
    staged_content = DEFINE_PASS_RE.sub(
        lambda m: f"{m.group(1)}{_c_string_literal(credentials.password)}{m.group(3)}",
        staged_content,
        count=1,
    )

    env = dict(os.environ)
    if arduino_data_dir is not None:
        env["ARDUINO_DIRECTORIES_DATA"] = str(arduino_data_dir)

    try:
        staged_sketch_dir.mkdir(parents=True, exist_ok=True)
        (staged_sketch_dir / sketch_path.name).write_text(staged_content, encoding="utf-8")

        cmd = [
            arduino_cli_path,
            "compile",
            "--fqbn",
            TARGET_FQBN,
            "--build-path",
            str(build_output_dir),
            str(staged_sketch_dir),
        ]
        try:
            res = runner(cmd, env, 900.0)
        except subprocess.TimeoutExpired as exc:
            partial = ((exc.stdout or "") if isinstance(exc.stdout, str) else "") + "\n" + (
                (exc.stderr or "") if isinstance(exc.stderr, str) else ""
            )
            logger.write_artifact_log("compile.log", partial.strip())
            raise CompileError("arduino-cli compile timed out after 900s. Check compile.log.") from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise CompileError(f"arduino-cli compile invocation failed: {exc}") from exc
        compile_output = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
        logger.write_artifact_log("compile.log", compile_output)
        if res.returncode != 0:
            raise CompileError(f"arduino-cli compile failed (exit {res.returncode}). Check compile.log.")
    finally:
        shutil.rmtree(work_dir / "staged_sketch", ignore_errors=True)

    flash_mode, flash_freq, flash_size, segments = parse_flash_args(
        build_output_dir / "flash_args",
        build_output_dir,
        max_app_bytes=max_app_bytes,
    )
    app_seg = next(seg for seg in segments if seg.offset == "0x10000")
    artifact = BuildArtifact(
        fqbn=TARGET_FQBN,
        build_path=str(build_output_dir),
        flash_mode=flash_mode,
        flash_freq=flash_freq,
        flash_size=flash_size,
        max_app_bytes=max_app_bytes,
        app_size_bytes=app_seg.size_bytes,
        app_sha256=app_seg.sha256,
        psram_enabled=psram_enabled,
        pins_verified=pins_ok,
        credential_source=credentials.source,
        segments=segments,
    )
    logger.log("compile", "succeeded", "Firmware compiled and flash_args verified.", details=artifact.to_dict())
    return artifact
