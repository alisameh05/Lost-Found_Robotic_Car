"""Verified ESP32-CAM flashing with baud fallback, bounded retries, and verify-flash."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from .compiler import BuildArtifact
from .diagnostics import DiagnosticLogger, ExitCode, classify_esptool_failure, run_with_esptool_cfg
from .discovery import CommandRunner, default_command_runner

VALID_UPLOAD_SPEEDS = (57600, 115200, 256000, 460800, 512000, 921600)
MAX_TOTAL_FLASH_ATTEMPTS = 6


class SafetyAbortError(RuntimeError):
    """Raised when an unauthorized destructive action such as erase-flash is requested."""


@dataclass(frozen=True)
class FlashAttempt:
    """Recorded execution trace for one flash or verify attempt."""

    action: str
    baud: int
    before_mode: str
    exit_code: int
    succeeded: bool
    trace_enabled: bool
    output_excerpt: str


@dataclass(frozen=True)
class FlashResult:
    """Result of firmware upload and explicit flash verification."""

    uploaded: bool
    verified: bool
    baud_used: int | None
    failure_code: ExitCode
    error: str | None = None
    attempts: list[FlashAttempt] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize flash result for JSON reports."""
        return asdict(self)


def build_baud_ladder(requested_speed: int) -> list[int]:
    """Build bounded baud-rate fallback order starting from requested speed."""
    if requested_speed not in VALID_UPLOAD_SPEEDS:
        raise ValueError(f"Unsupported upload speed: {requested_speed}")
    ladder = [requested_speed]
    for fallback in (115200, 57600):
        if fallback < requested_speed and fallback not in ladder:
            ladder.append(fallback)
    return ladder


def _segment_args(build: BuildArtifact) -> list[str]:
    args: list[str] = []
    for seg in build.segments:
        args.extend([seg.offset, seg.path])
    return args


def flash_and_verify(
    *,
    esptool_path: str,
    port: str,
    build: BuildArtifact,
    logger: DiagnosticLogger,
    upload_speed: int = 115200,
    before_mode: str = "default-reset",
    esptool_cfg_content: str | None = None,
    arduino_cli_path: str | None = None,
    allow_full_erase: bool = False,
    confirm_full_erase: bool = False,
    runner: CommandRunner = default_command_runner,
) -> FlashResult:
    """Flash parsed build segments with baud fallback and explicit verify-flash."""
    if allow_full_erase and not confirm_full_erase:
        raise SafetyAbortError("Full-flash erase requested without explicit confirmation.")

    baud_ladder = build_baud_ladder(upload_speed)
    attempts: list[FlashAttempt] = []
    seg_args = _segment_args(build)
    common_flash_flags = [
        "--flash-mode",
        build.flash_mode,
        "--flash-freq",
        build.flash_freq,
        "--flash-size",
        build.flash_size,
    ]

    if allow_full_erase and confirm_full_erase:
        erase_cmd = [
            esptool_path,
            "--chip",
            "esp32",
            "--port",
            port,
            "--baud",
            str(baud_ladder[0]),
            "--before",
            before_mode,
            "--after",
            "no-reset-stub",
            "erase-flash",
        ]
        res = run_with_esptool_cfg(erase_cmd, runner, cfg_content=esptool_cfg_content, timeout=60.0)
        rc, out = res.returncode, ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
        logger.write_artifact_log("esptool-erase-flash.log", out)
        attempts.append(FlashAttempt("erase-flash", baud_ladder[0], before_mode, rc, rc == 0, False, out[:600]))
        if rc != 0:
            code, reason = classify_esptool_failure(out, rc)
            return FlashResult(False, False, None, code, reason, attempts)
        before_mode = "no-reset"

    uploaded = False
    verified = False
    baud_used: int | None = None
    last_code = ExitCode.FLASH_OR_VERIFY_FAILED
    last_error = "Flash did not succeed."

    attempt_num = 0
    for baud in baud_ladder:
        for retry_idx in range(2):
            if attempt_num >= MAX_TOTAL_FLASH_ATTEMPTS:
                break
            attempt_num += 1
            trace = retry_idx > 0 or baud != baud_ladder[0]
            current_before = before_mode if (retry_idx == 0 or before_mode == "no-reset") else "default-reset"
            write_cmd = [
                esptool_path,
                "--chip",
                "esp32",
                "--port",
                port,
                "--baud",
                str(baud),
                "--before",
                current_before,
                "--after",
                "no-reset-stub",
            ]
            if trace:
                write_cmd.append("--trace")
            write_cmd.extend(["write-flash", "-z", *common_flash_flags, *seg_args])

            res = run_with_esptool_cfg(write_cmd, runner, cfg_content=esptool_cfg_content, timeout=180.0)
            rc, out = res.returncode, ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
            logger.write_artifact_log(f"flash-write-attempt-{attempt_num}.log", out)
            attempts.append(
                FlashAttempt("write-flash", baud, current_before, rc, rc == 0, trace, out[:600])
            )
            if rc != 0:
                last_code, last_error = classify_esptool_failure(out, rc)
                logger.record_troubleshooting(
                    "flash_write",
                    f"write-flash failed at {baud} baud ({last_error}).",
                    "Stepping down baud or retrying with --trace enabled.",
                    f"Attempt {attempt_num} exited {rc}.",
                )
                if last_code == ExitCode.PORT_LOCKED:
                    return FlashResult(False, False, None, last_code, last_error, attempts)
                continue

            uploaded = True
            baud_used = baud

            verify_cmd = [
                esptool_path,
                "--chip",
                "esp32",
                "--port",
                port,
                "--baud",
                str(baud),
                "--before",
                "no-reset",
                "--after",
                "no-reset",
                "verify-flash",
                *common_flash_flags,
                *seg_args,
            ]
            v_res = run_with_esptool_cfg(verify_cmd, runner, cfg_content=esptool_cfg_content, timeout=120.0)
            v_rc, v_out = v_res.returncode, ((v_res.stdout or "") + "\n" + (v_res.stderr or "")).strip()
            logger.write_artifact_log(f"flash-verify-attempt-{attempt_num}.log", v_out)
            attempts.append(
                FlashAttempt("verify-flash", baud, "no-reset", v_rc, v_rc == 0, False, v_out[:600])
            )
            if v_rc == 0:
                verified = True
                logger.log(
                    "flash_verify",
                    "verified",
                    f"Flashed and verified {len(build.segments)} segments at {baud} baud.",
                )
                return FlashResult(True, True, baud_used, ExitCode.SUCCESS, None, attempts)

            last_code, last_error = classify_esptool_failure(v_out, v_rc)
            logger.record_troubleshooting(
                "flash_verify",
                f"verify-flash failed at {baud} baud ({last_error}).",
                "Retrying write-flash + verify-flash at lower baud.",
                f"verify-flash exited {v_rc}.",
            )
        if attempt_num >= MAX_TOTAL_FLASH_ATTEMPTS:
            break

    if not verified and arduino_cli_path and last_code != ExitCode.PORT_LOCKED:
        cli_cmd = [
            arduino_cli_path,
            "upload",
            "--fqbn",
            build.fqbn,
            "--port",
            port,
            "--input-dir",
            build.build_path,
        ]
        cli_res = run_with_esptool_cfg(cli_cmd, runner, cfg_content=None, timeout=180.0)
        cli_rc, cli_out = cli_res.returncode, ((cli_res.stdout or "") + "\n" + (cli_res.stderr or "")).strip()
        logger.write_artifact_log("flash-arduino-cli-upload.log", cli_out)
        attempts.append(FlashAttempt("arduino-cli-upload", baud_ladder[0], "default-reset", cli_rc, cli_rc == 0, False, cli_out[:600]))
        if cli_rc == 0:
            uploaded = True
            verify_cmd = [
                esptool_path,
                "--chip",
                "esp32",
                "--port",
                port,
                "--baud",
                "115200",
                "--before",
                "default-reset",
                "--after",
                "no-reset",
                "verify-flash",
                *common_flash_flags,
                *seg_args,
            ]
            v_res = run_with_esptool_cfg(verify_cmd, runner, cfg_content=esptool_cfg_content, timeout=120.0)
            v_rc, v_out = v_res.returncode, ((v_res.stdout or "") + "\n" + (v_res.stderr or "")).strip()
            logger.write_artifact_log("flash-verify-after-cli.log", v_out)
            attempts.append(FlashAttempt("verify-flash", 115200, "default-reset", v_rc, v_rc == 0, False, v_out[:600]))
            if v_rc == 0:
                return FlashResult(True, True, 115200, ExitCode.SUCCESS, None, attempts)
            last_code, last_error = classify_esptool_failure(v_out, v_rc)

    return FlashResult(uploaded, verified, baud_used, last_code, last_error, attempts)
