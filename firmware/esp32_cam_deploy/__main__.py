"""CLI orchestrator for autonomous ESP32-CAM diagnostics, build, flash, and validation."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .compiler import CompileError, compile_sketch, resolve_credentials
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
        print(f"Launch app: {report.launch_command}")
    print(f"Status: {report.classification} (exit {report.exit_code}) | Report: {target_json}")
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
        return missing
    return list(discovery.missing_components)


def run_cli(
    argv: list[str] | None = None,
    *,
    repo_root: Path = REPO_ROOT,
) -> int:
    """Execute the full ESP32-CAM deployment workflow and return a deterministic exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)

    redactor = SecretRedactor()
    redactor.register(
        ssid=args.wifi_ssid or os.environ.get("LAF_ESP32_WIFI_SSID"),
        password=args.wifi_password or os.environ.get("LAF_ESP32_WIFI_PASSWORD"),
    )

    resolved_repo = repo_root.resolve()
    log_dir = (args.log_dir or default_log_dir()).resolve()
    if log_dir.is_relative_to(resolved_repo):
        print("Error: --log-dir must reside outside the Git repository.", file=sys.stderr)
        return int(ExitCode.SAFETY_ABORT)
    if args.json_report is not None and args.json_report.resolve().is_relative_to(resolved_repo):
        print("Error: --json-report must reside outside the Git repository.", file=sys.stderr)
        return int(ExitCode.SAFETY_ABORT)
    if args.wifi_config_path is not None and args.wifi_config_path.resolve().is_relative_to(resolved_repo):
        print("Error: --wifi-config-path must reside outside the Git repository.", file=sys.stderr)
        return int(ExitCode.SAFETY_ABORT)
    logger = DiagnosticLogger(log_dir, redactor=redactor)

    if args.allow_full_erase and not args.confirm_full_erase:
        report = DeployReport(
            status="aborted",
            exit_code=int(ExitCode.SAFETY_ABORT),
            classification="SAFETY_ABORT",
            failure_stage="preflight",
            remediation="Full-flash erase requires explicit --confirm-full-erase authorization.",
            log_dir=str(log_dir),
        )
        return _finalize(report, logger, redactor, args.json_report)

    discovery = discover_environment(requested_port=args.port, repo_root=repo_root)
    logger.log("discovery", "completed", "Environment and serial port discovery finished.", details=discovery.to_dict())

    report = DeployReport(
        status="in_progress",
        exit_code=int(ExitCode.SUCCESS),
        classification="IN_PROGRESS",
        log_dir=str(log_dir),
        discovery=discovery.to_dict(),
    )

    missing = _check_missing_for_mode(discovery, compile_only=bool(args.compile_only))
    if missing:
        report.status = "failed"
        report.exit_code = int(ExitCode.ENV_MISSING)
        report.classification = "ENV_MISSING"
        report.failure_stage = "discovery"
        report.remediation = f"Missing required components: {', '.join(missing)}"
        return _finalize(report, logger, redactor, args.json_report)

    if not args.compile_only and discovery.selected_port is None:
        report.status = "failed"
        report.exit_code = int(ExitCode.PORT_NOT_FOUND_OR_AMBIGUOUS)
        report.classification = "PORT_NOT_FOUND_OR_AMBIGUOUS"
        report.failure_stage = "discovery"
        report.remediation = discovery.port_issue or "No active ESP32-CAM COM port available."
        return _finalize(report, logger, redactor, args.json_report)

    bootloader_res: BootloaderResult | None = None
    if not args.compile_only:
        assert discovery.selected_port is not None
        assert discovery.esptool is not None
        port_name = discovery.selected_port.port

        sniff = sniff_uart0(port_name)
        logger.log(
            "serial_access",
            "uart0_sniff",
            f"Passive UART0 sniff on {port_name}: opened={sniff.opened}, bytes={sniff.bytes_read}",
            details={"opened": sniff.opened, "locked": sniff.locked, "bytes_read": sniff.bytes_read},
        )
        if sniff.locked:
            report.status = "failed"
            report.exit_code = int(ExitCode.PORT_LOCKED)
            report.classification = "PORT_LOCKED"
            report.failure_stage = "serial_access"
            report.serial_diagnostics = {"sniff": {"opened": False, "locked": True, "error": sniff.error}}
            report.remediation = (
                f"Serial port {port_name} is locked by another process. "
                "Close Arduino IDE Serial Monitor or any serial terminal."
            )
            return _finalize(report, logger, redactor, args.json_report)

        if args.diagnose_only:
            bootloader_res = enter_bootloader(
                esptool_path=discovery.esptool.path,
                port=port_name,
                logger=logger,
            )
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
                if mac_rc == 0:
                    mac_info = mac_out
                _, fid_rc, fid_out = run_esptool_probe(
                    discovery.esptool.path,
                    port_name,
                    "flash-id",
                    before_mode="no-reset",
                    after_mode="no-reset",
                )
                if fid_rc == 0:
                    flash_info = fid_out

            report.serial_diagnostics = {
                "sniff": {"opened": sniff.opened, "bytes_read": sniff.bytes_read, "excerpt": sniff.text[:400]},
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
                report.status = "failed"
                report.exit_code = int(ExitCode.PORT_LOCKED)
                report.classification = "PORT_LOCKED"
                report.failure_stage = "serial_access"
                report.remediation = bootloader_res.error
            elif not bootloader_res.synced:
                report.status = "blocked"
                report.exit_code = int(ExitCode.BOOTLOADER_BLOCKED)
                report.classification = "BOOTLOADER_BLOCKED"
                report.failure_stage = "bootloader_sync"
                report.hardware_blocked_reason = bootloader_res.error
                report.remediation = (
                    "Auto-reset into ROM bootloader failed across all software DTR/RTS strategies. "
                    "Use -ManualBootloaderFallback (hold IO0 + tap RST) or verify hardware auto-reset wiring."
                )
            else:
                report.status = "passed"
                report.exit_code = int(ExitCode.SUCCESS)
                report.classification = "SUCCESS"
                report.remediation = "Serial diagnostics and bootloader communication verified."
            return _finalize(report, logger, redactor, args.json_report)

    # Compilation stage
    assert discovery.arduino_cli is not None
    sketch_path = Path(discovery.sketch_path)
    arduino_data_dir = Path(discovery.arduino_data_dir) if discovery.arduino_data_dir else None
    try:
        creds = resolve_credentials(
            sketch_path=sketch_path,
            wifi_ssid=args.wifi_ssid,
            wifi_password=args.wifi_password,
            wifi_config_path=args.wifi_config_path,
            require_real_credentials=not bool(args.compile_only),
            repo_root=repo_root,
            redactor=redactor,
        )
        build_artifact = compile_sketch(
            arduino_cli_path=discovery.arduino_cli.path,
            sketch_path=sketch_path,
            credentials=creds,
            logger=logger,
            arduino_data_dir=arduino_data_dir,
            core_version=discovery.esp32_core_version,
            repo_root=repo_root,
        )
    except CompileError as exc:
        logger.log("compile", "failed", str(exc), level="ERROR")
        report.status = "failed"
        report.exit_code = int(ExitCode.COMPILE_FAILED)
        report.classification = "COMPILE_FAILED"
        report.failure_stage = "compile"
        report.remediation = str(exc)
        return _finalize(report, logger, redactor, args.json_report)

    report.build = build_artifact.to_dict()
    if args.compile_only:
        report.status = "passed"
        report.exit_code = int(ExitCode.SUCCESS)
        report.classification = "SUCCESS"
        report.remediation = "Compilation and flash_args verification succeeded."
        return _finalize(report, logger, redactor, args.json_report)

    # Bootloader stage
    assert discovery.selected_port is not None
    assert discovery.esptool is not None
    port_name = discovery.selected_port.port

    bootloader_res = enter_bootloader(
        esptool_path=discovery.esptool.path,
        port=port_name,
        logger=logger,
    )
    if not bootloader_res.synced and bootloader_res.hardware_blocked and args.manual_bootloader_fallback:
        bootloader_res = wait_for_manual_bootloader(
            esptool_path=discovery.esptool.path,
            port=port_name,
            logger=logger,
        )

    report.serial_diagnostics["bootloader"] = {
        "synced": bootloader_res.synced,
        "strategy_used": bootloader_res.strategy_used,
        "before_mode": bootloader_res.before_mode,
        "hardware_blocked": bootloader_res.hardware_blocked,
        "port_locked": bootloader_res.port_locked,
        "error": bootloader_res.error,
        "attempts": [a.__dict__ for a in bootloader_res.attempts],
    }

    if bootloader_res.port_locked:
        report.status = "failed"
        report.exit_code = int(ExitCode.PORT_LOCKED)
        report.classification = "PORT_LOCKED"
        report.failure_stage = "serial_access"
        report.remediation = bootloader_res.error
        return _finalize(report, logger, redactor, args.json_report)

    if not bootloader_res.synced:
        report.status = "blocked"
        report.exit_code = int(ExitCode.BOOTLOADER_BLOCKED)
        report.classification = "BOOTLOADER_BLOCKED"
        report.failure_stage = "bootloader_sync"
        report.hardware_blocked_reason = bootloader_res.error
        report.remediation = (
            "All software bootloader strategies failed on an openable CH340 port. "
            "Retry with -ManualBootloaderFallback (hold IO0 + tap RST) or inspect GND/R & EN auto-reset wiring."
        )
        return _finalize(report, logger, redactor, args.json_report)

    # Flash & verify stage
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
        report.status = "aborted"
        report.exit_code = int(ExitCode.SAFETY_ABORT)
        report.classification = "SAFETY_ABORT"
        report.failure_stage = "flash_write"
        report.remediation = str(exc)
        return _finalize(report, logger, redactor, args.json_report)

    report.flash = flash_res.to_dict()
    if not flash_res.verified:
        report.status = "failed"
        report.exit_code = int(flash_res.failure_code)
        report.classification = flash_res.failure_code.name
        report.failure_stage = "flash_verify" if flash_res.uploaded else "flash_write"
        report.remediation = flash_res.error
        return _finalize(report, logger, redactor, args.json_report)

    # Post-upload reset & boot monitoring (open UART0 before pulsing RTS reset)
    _, boot_analysis = monitor_boot_log(
        port=port_name,
        logger=logger,
        timeout_s=args.boot_timeout,
        trigger_rts_reset=True,
    )
    if (
        not boot_analysis.normal_flash_boot
        and not boot_analysis.brownout_detected
        and not boot_analysis.watchdog_or_panic
    ):
        reset_ok, reset_method = post_upload_reset(
            esptool_path=discovery.esptool.path,
            port=port_name,
            logger=logger,
            cfg_content=bootloader_res.esptool_cfg_content,
        )
        if reset_ok:
            _, boot_analysis = monitor_boot_log(port=port_name, logger=logger, timeout_s=args.boot_timeout)
            report.boot["post_reset_method"] = reset_method

    report.boot.update(boot_analysis.to_dict())

    fault = boot_analysis.classify_fault(skip_validate=bool(args.skip_validate))
    if fault is not None:
        fault_code, fault_stage, fault_msg = fault
        report.status = "failed"
        report.exit_code = int(fault_code)
        report.classification = fault_code.name
        report.failure_stage = fault_stage
        report.remediation = fault_msg
        return _finalize(report, logger, redactor, args.json_report)

    if args.skip_validate:
        report.status = "passed"
        report.exit_code = int(ExitCode.SUCCESS)
        report.classification = "SUCCESS"
        report.remediation = "Flash, verification, normal boot, and camera init succeeded (-SkipValidate)."
        return _finalize(report, logger, redactor, args.json_report)

    assert boot_analysis.wifi_ip is not None
    validation = validate_camera_endpoints(boot_analysis.wifi_ip, logger=logger)
    report.validation = validation.to_dict()
    if not validation.passed:
        report.status = "failed"
        report.exit_code = int(ExitCode.NETWORK_OR_ENDPOINT_FAILED)
        report.classification = "NETWORK_OR_ENDPOINT_FAILED"
        report.failure_stage = "endpoint_http"
        report.remediation = "; ".join(validation.errors) or "HTTP/MJPEG endpoint validation failed."
        return _finalize(report, logger, redactor, args.json_report)

    report.status = "passed"
    report.exit_code = int(ExitCode.SUCCESS)
    report.classification = "SUCCESS"
    report.launch_command = f"./launch.ps1 -BluetoothTerminal -RobotCameraUrl {validation.stream_url}"
    report.remediation = "ESP32-CAM flashed, verified, booted, and validated end-to-end."
    return _finalize(report, logger, redactor, args.json_report)


def main() -> None:
    """Module entrypoint returning exit codes to the caller."""
    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()
