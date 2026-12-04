"""Unit tests for credential staging, secret redaction, FQBN validation, and flash_args parsing."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from firmware.esp32_cam_deploy.compiler import (
    CompileError,
    compile_sketch,
    parse_flash_args,
    resolve_credentials,
    verify_ai_thinker_pins,
)
from firmware.esp32_cam_deploy.diagnostics import DiagnosticLogger, SecretRedactor
from firmware.esp32_cam_deploy.discovery import DEFAULT_SKETCH_PATH


def test_secret_redactor_scrubs_passwords_ssids_and_defines() -> None:
    redactor = SecretRedactor()
    redactor.register(ssid="HomeRouter6510", password="SuperSecretPass!99")

    raw = (
        '#define WIFI_SSID "HomeRouter6510"\n'
        '#define WIFI_PASSWORD "SuperSecretPass!99"\n'
        "Connecting to Wi-Fi SSID: HomeRouter6510\n"
        '{"password": "SuperSecretPass!99", "extra": "HomeRouter6510"}\n'
    )
    scrubbed = redactor.redact_text(raw)
    assert "SuperSecretPass!99" not in scrubbed
    assert "HomeRouter6510" not in scrubbed
    assert "[REDACTED]" in scrubbed


def test_resolve_credentials_rejects_placeholders_and_in_repo_config(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sketch = repo / "firmware" / "esp32_cam_serial_terminal" / "esp32_cam_serial_terminal.ino"
    sketch.parent.mkdir(parents=True)
    sketch.write_text('#define WIFI_SSID "YOUR_WIFI_SSID"\n#define WIFI_PASSWORD "YOUR_WIFI_PASSWORD"\n', encoding="utf-8")

    with pytest.raises(CompileError, match="Placeholder Wi-Fi credentials"):
        resolve_credentials(sketch_path=sketch, require_real_credentials=True, repo_root=repo)

    # Compile-only allows placeholders
    creds = resolve_credentials(sketch_path=sketch, require_real_credentials=False, repo_root=repo)
    assert creds.is_placeholder is True

    # Config inside repo is rejected
    in_repo_cfg = repo / "wifi.json"
    in_repo_cfg.write_text('{"ssid": "Net", "password": "Password123"}', encoding="utf-8")
    with pytest.raises(CompileError, match="outside the Git repository"):
        resolve_credentials(sketch_path=sketch, wifi_config_path=in_repo_cfg, repo_root=repo)

    # Config outside repo succeeds
    ext_cfg = tmp_path / "wifi.json"
    ext_cfg.write_text(json.dumps({"ssid": "LabNet", "password": "Password123"}), encoding="utf-8")
    redactor = SecretRedactor()
    ext_creds = resolve_credentials(sketch_path=sketch, wifi_config_path=ext_cfg, repo_root=repo, redactor=redactor)
    assert ext_creds.ssid == "LabNet"
    assert "Password123" not in redactor.redact_text("leak=Password123")


def test_verify_ai_thinker_pins_on_real_sketch() -> None:
    sketch_text = DEFAULT_SKETCH_PATH.read_text(encoding="utf-8")
    assert verify_ai_thinker_pins(sketch_text) is True
    assert verify_ai_thinker_pins(sketch_text.replace("#define PWDN_GPIO_NUM  32", "#define PWDN_GPIO_NUM  99")) is False


def test_parse_flash_args_and_compile_sketch_cleans_staged_source(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sketch = repo / "firmware" / "esp32_cam_serial_terminal" / "esp32_cam_serial_terminal.ino"
    sketch.parent.mkdir(parents=True)
    real_sketch = DEFAULT_SKETCH_PATH.read_text(encoding="utf-8")
    sketch.write_text(real_sketch, encoding="utf-8")

    arduino_data = tmp_path / "Arduino15"
    core_dir = arduino_data / "packages" / "esp32" / "hardware" / "esp32" / "3.3.13"
    core_dir.mkdir(parents=True)
    (core_dir / "boards.txt").write_text(
        "esp32cam.upload.maximum_size=3145728\nesp32cam.build.defines=-DBOARD_HAS_PSRAM\n",
        encoding="utf-8",
    )

    build_root = tmp_path / "external_build"
    logger = DiagnosticLogger(tmp_path / "logs")
    redactor = SecretRedactor()
    creds = resolve_credentials(
        sketch_path=sketch,
        wifi_ssid="PrivateLabSSID",
        wifi_password="TopSecretWifiPassword",
        repo_root=repo,
        redactor=redactor,
    )
    logger.redactor = redactor

    def runner(cmd, env, timeout):
        build_path = Path(cmd[cmd.index("--build-path") + 1])
        staged_dir = Path(cmd[-1])
        staged_ino = staged_dir / sketch.name
        assert 'WIFI_SSID "PrivateLabSSID"' in staged_ino.read_text(encoding="utf-8")
        assert 'WIFI_PASSWORD "TopSecretWifiPassword"' in staged_ino.read_text(encoding="utf-8")
        for fname, content in (
            ("esp32_cam_serial_terminal.ino.bootloader.bin", b"BOOT"),
            ("esp32_cam_serial_terminal.ino.partitions.bin", b"PART"),
            ("boot_app0.bin", b"APP0"),
            ("esp32_cam_serial_terminal.ino.bin", b"MAINAPP"),
        ):
            (build_path / fname).write_bytes(content)
        (build_path / "flash_args").write_text(
            "--flash_mode dio --flash_freq 80m --flash_size 4MB "
            "0x1000 esp32_cam_serial_terminal.ino.bootloader.bin "
            "0x8000 esp32_cam_serial_terminal.ino.partitions.bin "
            "0xe000 boot_app0.bin "
            "0x10000 esp32_cam_serial_terminal.ino.bin\n",
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(cmd, 0, stdout="Compiled with TopSecretWifiPassword", stderr="")

    artifact = compile_sketch(
        arduino_cli_path="arduino-cli.exe",
        sketch_path=sketch,
        credentials=creds,
        logger=logger,
        arduino_data_dir=arduino_data,
        core_version="3.3.13",
        build_root=build_root,
        repo_root=repo,
        runner=runner,
    )
    assert artifact.flash_mode == "dio"
    assert artifact.flash_size == "4MB"
    assert [seg.offset for seg in artifact.segments] == ["0x1000", "0x8000", "0xe000", "0x10000"]
    assert not (build_root / "staged_sketch").exists()
    assert "TopSecretWifiPassword" not in (logger.log_dir / "compile.log").read_text(encoding="utf-8")

    # Also verify staged cleanup on failure
    def failing_runner(cmd, env, timeout):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="fatal error: TopSecretWifiPassword")

    with pytest.raises(CompileError):
        compile_sketch(
            arduino_cli_path="arduino-cli.exe",
            sketch_path=sketch,
            credentials=creds,
            logger=logger,
            arduino_data_dir=arduino_data,
            core_version="3.3.13",
            build_root=tmp_path / "external_build_fail",
            repo_root=repo,
            runner=failing_runner,
        )
    assert not (tmp_path / "external_build_fail" / "staged_sketch").exists()
    assert "TopSecretWifiPassword" not in (logger.log_dir / "compile.log").read_text(encoding="utf-8")


def test_parse_flash_args_rejects_oversized_binary(tmp_path: Path) -> None:
    (tmp_path / "app.bin").write_bytes(b"\x00" * 1024)
    fa = tmp_path / "flash_args"
    fa.write_text("--flash_mode qio --flash_freq 80m --flash_size 4MB 0x10000 app.bin", encoding="utf-8")
    with pytest.raises(CompileError, match="exceeds max"):
        parse_flash_args(fa, tmp_path, max_app_bytes=512)
