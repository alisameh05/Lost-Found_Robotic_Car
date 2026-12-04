"""Mocked esptool/arduino-cli tests for baud step-down, retries, verify-flash, and erase guard."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from firmware.esp32_cam_deploy.compiler import BuildArtifact, FlashSegment
from firmware.esp32_cam_deploy.diagnostics import DiagnosticLogger, ExitCode
from firmware.esp32_cam_deploy.flasher import (
    MAX_TOTAL_FLASH_ATTEMPTS,
    SafetyAbortError,
    build_baud_ladder,
    flash_and_verify,
)


def _sample_build(tmp_path: Path) -> BuildArtifact:
    return BuildArtifact(
        fqbn="esp32:esp32:esp32cam",
        build_path=str(tmp_path),
        flash_mode="dio",
        flash_freq="80m",
        flash_size="4MB",
        max_app_bytes=3145728,
        app_size_bytes=1234,
        app_sha256="abc",
        psram_enabled=True,
        pins_verified=True,
        credential_source="cli",
        segments=[
            FlashSegment("0x1000", str(tmp_path / "boot.bin"), 10, "a"),
            FlashSegment("0x10000", str(tmp_path / "app.bin"), 1234, "b"),
        ],
    )


def test_build_baud_ladder_steps_down_from_high_speed() -> None:
    assert build_baud_ladder(460800) == [460800, 115200, 57600]
    assert build_baud_ladder(115200) == [115200, 57600]
    assert build_baud_ladder(57600) == [57600]


def test_flash_and_verify_refuses_unconfirmed_full_erase(tmp_path: Path) -> None:
    logger = DiagnosticLogger(tmp_path / "logs")
    with pytest.raises(SafetyAbortError):
        flash_and_verify(
            esptool_path="esptool.exe",
            port="COM5",
            build=_sample_build(tmp_path),
            logger=logger,
            allow_full_erase=True,
            confirm_full_erase=False,
        )


def test_flash_and_verify_steps_down_baud_and_runs_explicit_verify_flash(tmp_path: Path) -> None:
    logger = DiagnosticLogger(tmp_path / "logs")
    invocations: list[list[str]] = []

    def runner(cmd, env, timeout):
        invocations.append(list(cmd))
        assert "erase-flash" not in cmd
        assert "-e" not in cmd
        baud = cmd[cmd.index("--baud") + 1]
        if "write-flash" in cmd and baud == "460800":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Packet content transfer stopped")
        if "write-flash" in cmd and baud == "115200":
            assert "--trace" in cmd
            assert cmd[cmd.index("--after") + 1] == "no-reset-stub"
            return subprocess.CompletedProcess(cmd, 0, stdout="Wrote 1234 bytes", stderr="")
        if "verify-flash" in cmd and baud == "115200":
            assert cmd[cmd.index("--before") + 1] == "no-reset"
            assert cmd[cmd.index("--after") + 1] == "no-reset"
            return subprocess.CompletedProcess(cmd, 0, stdout="Verify OK", stderr="")
        return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="unexpected")

    res = flash_and_verify(
        esptool_path="esptool.exe",
        port="COM5",
        build=_sample_build(tmp_path),
        logger=logger,
        upload_speed=460800,
        runner=runner,
    )
    assert res.uploaded is True
    assert res.verified is True
    assert res.baud_used == 115200
    assert res.failure_code == ExitCode.SUCCESS
    assert any("verify-flash" in cmd for cmd in invocations)


def test_flash_and_verify_enforces_bounded_retries_and_no_erase(tmp_path: Path) -> None:
    logger = DiagnosticLogger(tmp_path / "logs")
    calls: list[list[str]] = []

    def runner(cmd, env, timeout):
        calls.append(list(cmd))
        assert "erase-flash" not in cmd
        return subprocess.CompletedProcess(
            cmd, 2, stdout="", stderr="A fatal error occurred: Failed to connect to ESP32: No serial data received."
        )

    res = flash_and_verify(
        esptool_path="esptool.exe",
        port="COM5",
        build=_sample_build(tmp_path),
        logger=logger,
        upload_speed=460800,
        runner=runner,
    )
    assert res.verified is False
    assert res.failure_code == ExitCode.BOOTLOADER_BLOCKED
    assert len(calls) == MAX_TOTAL_FLASH_ATTEMPTS
