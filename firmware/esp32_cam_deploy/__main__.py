"""CLI orchestrator for autonomous ESP32-CAM diagnostics, build, flash, and validation."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .compiler import BuildArtifact, CompileError, UnsafePathError, compile_sketch, resolve_credentials
from .diagnostics import (
    DeployReport,
    DiagnosticLogger,
    ExitCode,
    SecretRedactor,
    default_log_dir,
    write_json_report,
)
from .discovery import REPO_ROOT, DiscoveryResult, discover_environment
from .flasher import VALID_UPLOAD_SPEEDS, SafetyAbortError, flash_and_verify
from .serial_control import (
    BootloaderResult,
    enter_bootloader,
    monitor_boot_log,
    post_upload_reset,
    run_esptool_probe,
    sniff_uart0,
    wait_for_manual_bootloader,
)
from .validator import validate_camera_endpoints


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for python -m firmware.esp32_cam_deploy."""
    parser = argparse.ArgumentParser(
        prog="esp32_cam_deploy",
        description="Autonomous ESP32-CAM diagnostics, build, flashing, reset, and HTTP/MJPEG validation.",
    )
    parser.add_argument("--port", help="Explicit COM port override (e.g., COM5).")
    parser.add_argument(
        "--upload-speed",
        type=int,
        default=115200,
        choices=VALID_UPLOAD_SPEEDS,
        help="Upload baud rate (default: 115200).",
    )
    parser.add_argument("--diagnose-only", action="store_true", help="Run discovery and serial diagnostics only.")
    parser.add_argument("--compile-only", action="store_true", help="Run discovery and compilation only.")
    parser.add_argument("--skip-validate", action="store_true", help="Skip Wi-Fi HTTP/MJPEG validation.")
    parser.add_argument("--wifi-ssid", help="Wi-Fi SSID (prefer env LAF_ESP32_WIFI_SSID).")
    parser.add_argument("--wifi-password", help="Wi-Fi password (prefer env LAF_ESP32_WIFI_PASSWORD).")
    parser.add_argument("--wifi-config-path", type=Path, help="External JSON file with ssid & password.")
    parser.add_argument(
        "--manual-bootloader-fallback",
        action="store_true",
        help="Prompt for minimal IO0+RST button press only if all software reset strategies fail.",
    )
    parser.add_argument("--log-dir", type=Path, help="Directory for structured JSONL and text logs.")
    parser.add_argument("--json-report", type=Path, help="Path to write structured JSON summary report.")
    parser.add_argument("--boot-timeout", type=float, default=25.0, help="Boot log monitor timeout in seconds.")
    parser.add_argument("--allow-full-erase", action="store_true", help="Opt-in to full flash erase.")
    parser.add_argument(
        "--confirm-full-erase",
        action="store_true",
        help="Explicitly confirm full flash erase when --allow-full-erase is set.",
    )
    return parser


def _fail_report(
    report: DeployReport,
    *,
    code: ExitCode,
    stage: str,
    remediation: str,
    status: str = "failed",
    hardware_blocked_reason: str | None = None,
) -> DeployReport:
    report.status = status
    report.exit_code = int(code)
    report.classification = code.name
    report.failure_stage = stage
    report.remediation = remediation
    if hardware_blocked_reason is not None:
        report.hardware_blocked_reason = hardware_blocked_reason
    return report


def _finalize(
    report: DeployReport,
    logger: DiagnosticLogger,
    redactor: SecretRedactor,
    json_report_path: Path | None,
) -> int:
    target_json = json_report_path or (logger.log_dir / "report.json")
    write_json_report(target_json, report, redactor)
    logger.log(
        "summary",
        "complete",
        f"Exit {report.exit_code} ({report.classification}): {report.remediation or 'OK'}",
        level="INFO" if report.exit_code == 0 else "ERROR",
    )
    if report.launch_command:
        sys.stdout.write(f"Launch app: {report.launch_command}\n")
    sys.stdout.write(f"Status: {report.classification} (exit {report.exit_code}) | Report: {target_json}\n")
    return int(report.exit_code)


def _check_missing_for_mode(discovery: DiscoveryResult, *, compile_only: bool) -> list[str]:
    if compile_only:
        missing: list[str] = []
        if not discovery.sketch_exists:
            missing.append(f"sketch:{discovery.sketch_path}")
        if discovery.arduino_cli is None:
            missing.append("arduino-cli")
        if discovery.esp32_core_version is None or not discovery.esp32cam_fqbn_valid:
            missing.append("esp32:esp32:esp32cam")
        elif not all(discovery.required_libraries_present.values()):
            missing.extend(
                f"core-lib:{name}" for name, ok in discovery.required_libraries_present.items() if not ok
            )
        return missing
    return list(discovery.missing_components)


def _run_diagnose_only(
    *,
    discovery: DiscoveryResult,
    port_name: str,
    sniff_excerpt: str,
    sniff_bytes: int,
    logger: DiagnosticLogger,
    report: DeployReport,
) -> DeployReport:
    assert discovery.esptool is not None
    bootloader_res = enter_bootloader(esptool_path=discovery.esptool.path, port=port_name, logger=logger)
    mac_info: str | None = None
    flash_info: str | None = None
    if bootloader_res.synced:
        _, mac_rc, mac_out = run_esptool_probe(
            discovery.esptool.path,
            port_name,
            "read-mac",
            before_mode=bootloader_res.before_mode,
            after_mode="no-reset",
            cfg_content=bootloader_res.esptool_cfg_content,
        )
        mac_info = mac_out if mac_rc == 0 else None
        _, fid_rc, fid_out = run_esptool_probe(
            discovery.esptool.path,
            port_name,
            "flash-id",
            before_mode="no-reset",
            after_mode="no-reset",
        )
        flash_info = fid_out if fid_rc == 0 else None

    report.serial_diagnostics = {
        "sniff": {"opened": True, "bytes_read": sniff_bytes, "excerpt": sniff_excerpt[:400]},
        "bootloader": {
            "synced": bootloader_res.synced,
            "strategy_used": bootloader_res.strategy_used,
            "hardware_blocked": bootloader_res.hardware_blocked,
            "port_locked": bootloader_res.port_locked,
            "error": bootloader_res.error,
            "attempts": [a.__dict__ for a in bootloader_res.attempts],
        },
        "mac_info": mac_info,
        "flash_info": flash_info,
    }
    if bootloader_res.port_locked:
        return _fail_report(
            report,
            code=ExitCode.PORT_LOCKED,
            stage="serial_access",
            remediation=bootloader_res.error or "Serial port locked.",
        )
    if not bootloader_res.synced:
        return _fail_report(
            report,
            code=ExitCode.BOOTLOADER_BLOCKED,
            stage="bootloader_sync",
            status="blocked",
            hardware_blocked_reason=bootloader_res.error,
            remediation=(
                "Auto-reset into ROM bootloader failed across all software DTR/RTS strategies. "
                "Use -ManualBootloaderFallback (hold IO0 + tap RST) or verify hardware auto-reset wiring."
            ),
        )
    report.status = "passed"
    report.exit_code = int(ExitCode.SUCCESS)
    report.classification = "SUCCESS"
    report.remediation = "Serial diagnostics and bootloader communication verified."
    return report


def _run_compile_stage(
    *,
    args: argparse.Namespace,
    discovery: DiscoveryResult,
    logger: DiagnosticLogger,
    redactor: SecretRedactor,
    repo_root: Path,
) -> tuple[BuildArtifact | None, tuple[ExitCode, str, str] | None]:
    assert discovery.arduino_cli is not None
    sketch_path = Path(discovery.sketch_path)
    arduino_data_dir = Path(discovery.arduino_data_dir) if discovery.arduino_data_dir else None
    try:
        creds = resolve_credentials(
            sketch_path=sketch_path,
            wifi_ssid=args.wifi_ssid,
            wifi_password=args.wifi_password,
            wifi_config_path=args.wifi_config_path,
            require_real_credentials=not (args.compile_only or args.skip_validate),
            repo_root=repo_root,
            redactor=redactor,
        )
        artifact = compile_sketch(
            arduino_cli_path=discovery.arduino_cli.path,
            sketch_path=sketch_path,
            credentials=creds,
            logger=logger,
            arduino_data_dir=arduino_data_dir,
            core_version=discovery.esp32_core_version,
            repo_root=repo_root,
        )
        return artifact, None
    except UnsafePathError as exc:
        logger.log("compile", "safety_abort", str(exc), level="ERROR")
        return None, (ExitCode.SAFETY_ABORT, "compile", str(exc))
    except CompileError as exc:
        logger.log("compile", "failed", str(exc), level="ERROR")
        return None, (ExitCode.COMPILE_FAILED, "compile", str(exc))


def _record_bootloader(report: DeployReport, res: BootloaderResult) -> None:
    report.serial_diagnostics["bootloader"] = {
        "synced": res.synced,
        "strategy_used": res.strategy_used,
        "before_mode": res.before_mode,
        "hardware_blocked": res.hardware_blocked,
        "port_locked": res.port_locked,
        "error": res.error,
        "attempts": [a.__dict__ for a in res.attempts],
    }


def _run_flash_and_boot(
    *,
    args: argparse.Namespace,
    discovery: DiscoveryResult,
    build_artifact: BuildArtifact,
    bootloader_res: BootloaderResult,
    port_name: str,
    logger: DiagnosticLogger,
    report: DeployReport,
) -> DeployReport:
    assert discovery.esptool is not None
    assert discovery.arduino_cli is not None
    try:
        flash_res = flash_and_verify(
            esptool_path=discovery.esptool.path,
            port=port_name,
            build=build_artifact,
            logger=logger,
            upload_speed=args.upload_speed,
            before_mode=bootloader_res.before_mode,
            esptool_cfg_content=bootloader_res.esptool_cfg_content,
            arduino_cli_path=discovery.arduino_cli.path,
            allow_full_erase=bool(args.allow_full_erase),
            confirm_full_erase=bool(args.confirm_full_erase),
        )
    except SafetyAbortError as exc:
        return _fail_report(
            report, code=ExitCode.SAFETY_ABORT, stage="flash_write", status="aborted", remediation=str(exc)
        )

    report.flash = flash_res.to_dict()
    if not flash_res.verified:
        return _fail_report(
            report,
            code=flash_res.failure_code,
            stage="flash_verify" if flash_res.uploaded else "flash_write",
            remediation=flash_res.error or "Flash write or verify failed.",
        )

    reset_ok, reset_method = post_upload_reset(
        esptool_path=discovery.esptool.path,
        port=port_name,
        logger=logger,
        cfg_content=bootloader_res.esptool_cfg_content,
    )
    report.boot["post_reset_method"] = reset_method
    _, boot_analysis = monitor_boot_log(
        port=port_name,
        logger=logger,
        timeout_s=args.boot_timeout,
        pulse_rts_on_open=not reset_ok,
    )
    if (
        not boot_analysis.normal_flash_boot
        and not boot_analysis.brownout_detected
        and not boot_analysis.watchdog_or_panic
    ):
        _, boot_analysis = monitor_boot_log(
            port=port_name,
            logger=logger,
            timeout_s=args.boot_timeout,
            pulse_rts_on_open=True,
        )

    report.boot.update(boot_analysis.to_dict())
    fault = boot_analysis.classify_outcome(skip_validate=bool(args.skip_validate))
    if fault is not None:
        code, stage, msg = fault
        return _fail_report(report, code=code, stage=stage, remediation=msg)

    if args.skip_validate:
        report.status = "passed"
        report.exit_code = int(ExitCode.SUCCESS)
        report.classification = "SUCCESS"
        report.remediation = "Flash, verification, normal boot, and camera init succeeded (-SkipValidate)."
        return report

    assert boot_analysis.wifi_ip is not None
    validation = validate_camera_endpoints(boot_analysis.wifi_ip, logger=logger)
    report.validation = validation.to_dict()
    if not validation.passed:
        return _fail_report(
            report,
            code=ExitCode.NETWORK_OR_ENDPOINT_FAILED,
            stage="endpoint_http",
            remediation="; ".join(validation.errors) or "HTTP/MJPEG endpoint validation failed.",
        )

    report.status = "passed"
    report.exit_code = int(ExitCode.SUCCESS)
    report.classification = "SUCCESS"
    report.launch_command = f"./launch.ps1 -BluetoothTerminal -RobotCameraUrl {validation.stream_url}"
    report.remediation = "ESP32-CAM flashed, verified, booted, and validated end-to-end."
    return report


def run_cli(
    argv: list[str] | None = None,
    *,
    repo_root: Path = REPO_ROOT,
) -> int:
    """Execute the full ESP32-CAM deployment workflow and return a deterministic exit code."""
    args = build_parser().parse_args(argv)
    redactor = SecretRedactor()
    redactor.register(
        ssid=args.wifi_ssid or os.environ.get("LAF_ESP32_CLI_WIFI_SSID") or os.environ.get("LAF_ESP32_WIFI_SSID"),
        password=(
            args.wifi_password
            or os.environ.get("LAF_ESP32_CLI_WIFI_PASSWORD")
            or os.environ.get("LAF_ESP32_WIFI_PASSWORD")
        ),
    )

    resolved_repo = repo_root.resolve()
    log_dir = (args.log_dir or default_log_dir()).resolve()
    if log_dir.is_relative_to(resolved_repo):
        sys.stderr.write("Error: --log-dir must reside outside the Git repository.\n")
        return int(ExitCode.SAFETY_ABORT)
    if args.json_report and args.json_report.resolve().is_relative_to(resolved_repo):
        sys.stderr.write("Error: --json-report must reside outside the Git repository.\n")
        return int(ExitCode.SAFETY_ABORT)

    logger = DiagnosticLogger(log_dir, redactor=redactor)
    report = DeployReport(status="in_progress", exit_code=0, classification="IN_PROGRESS", log_dir=str(log_dir))

    if args.allow_full_erase and not args.confirm_full_erase:
        return _finalize(
            _fail_report(
                report,
                code=ExitCode.SAFETY_ABORT,
                stage="preflight",
                status="aborted",
                remediation="Full-flash erase requires explicit --confirm-full-erase authorization.",
            ),
            logger,
            redactor,
            args.json_report,
        )

    discovery = discover_environment(requested_port=args.port, repo_root=repo_root)
    report.discovery = discovery.to_dict()
    logger.log("discovery", "completed", "Environment and serial port discovery finished.", details=report.discovery)

    missing = _check_missing_for_mode(discovery, compile_only=bool(args.compile_only))
    if missing:
        return _finalize(
            _fail_report(
                report,
                code=ExitCode.ENV_MISSING,
                stage="discovery",
                remediation=f"Missing required components: {', '.join(missing)}",
            ),
            logger,
            redactor,
            args.json_report,
        )

    if not args.compile_only and discovery.selected_port is None:
        return _finalize(
            _fail_report(
                report,
                code=ExitCode.PORT_NOT_FOUND_OR_AMBIGUOUS,
                stage="discovery",
                remediation=discovery.port_issue or "No active ESP32-CAM COM port available.",
            ),
            logger,
            redactor,
            args.json_report,
        )

    if not args.compile_only:
        assert discovery.selected_port is not None
        port_name = discovery.selected_port.port
        sniff = sniff_uart0(port_name)
        logger.log(
            "serial_access",
            "uart0_sniff",
            f"Passive UART0 sniff on {port_name}: opened={sniff.opened}, bytes={sniff.bytes_read}",
            details={"opened": sniff.opened, "locked": sniff.locked, "bytes_read": sniff.bytes_read},
        )
        if sniff.locked:
            report.serial_diagnostics = {"sniff": {"opened": False, "locked": True, "error": sniff.error}}
            return _finalize(
                _fail_report(
                    report,
                    code=ExitCode.PORT_LOCKED,
                    stage="serial_access",
                    remediation=f"Serial port {port_name} is locked by another process.",
                ),
                logger,
                redactor,
                args.json_report,
            )
        if args.diagnose_only:
            return _finalize(
                _run_diagnose_only(
                    discovery=discovery,
                    port_name=port_name,
                    sniff_excerpt=sniff.text,
                    sniff_bytes=sniff.bytes_read,
                    logger=logger,
                    report=report,
                ),
                logger,
                redactor,
                args.json_report,
            )

    build_artifact, compile_err = _run_compile_stage(
        args=args, discovery=discovery, logger=logger, redactor=redactor, repo_root=repo_root
    )
    if compile_err is not None or build_artifact is None:
        assert compile_err is not None
        code, stage, msg = compile_err
        return _finalize(
            _fail_report(
                report,
                code=code,
                stage=stage,
                status="aborted" if code == ExitCode.SAFETY_ABORT else "failed",
                remediation=msg,
            ),
            logger,
            redactor,
            args.json_report,
        )

    report.build = build_artifact.to_dict()
    if args.compile_only:
        report.status = "passed"
        report.exit_code = int(ExitCode.SUCCESS)
        report.classification = "SUCCESS"
        report.remediation = "Compilation and flash_args verification succeeded."
        return _finalize(report, logger, redactor, args.json_report)

    assert discovery.selected_port is not None and discovery.esptool is not None
    port_name = discovery.selected_port.port
    bootloader_res = enter_bootloader(esptool_path=discovery.esptool.path, port=port_name, logger=logger)
    if not bootloader_res.synced and bootloader_res.hardware_blocked and args.manual_bootloader_fallback:
        bootloader_res = wait_for_manual_bootloader(esptool_path=discovery.esptool.path, port=port_name, logger=logger)
    _record_bootloader(report, bootloader_res)

    if bootloader_res.port_locked:
        return _finalize(
            _fail_report(
                report,
                code=ExitCode.PORT_LOCKED,
                stage="serial_access",
                remediation=bootloader_res.error or "Serial port locked.",
            ),
            logger,
            redactor,
            args.json_report,
        )
    if not bootloader_res.synced:
        return _finalize(
            _fail_report(
                report,
                code=ExitCode.BOOTLOADER_BLOCKED,
                stage="bootloader_sync",
                status="blocked",
                hardware_blocked_reason=bootloader_res.error,
                remediation=(
                    "All software bootloader strategies failed on an openable CH340 port. "
                    "Retry with -ManualBootloaderFallback (hold IO0 + tap RST) or inspect GND/R & EN auto-reset wiring."
                ),
            ),
            logger,
            redactor,
            args.json_report,
        )

    return _finalize(
        _run_flash_and_boot(
            args=args,
            discovery=discovery,
            build_artifact=build_artifact,
            bootloader_res=bootloader_res,
            port_name=port_name,
            logger=logger,
            report=report,
        ),
        logger,
        redactor,
        args.json_report,
    )


def main() -> None:
    """Module entrypoint returning exit codes to the caller."""
    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()
