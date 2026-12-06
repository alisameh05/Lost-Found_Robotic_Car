# ESP32-CAM Autonomous Deployment Guide

One-command Windows deployment, serial/hardware diagnostics, verified flashing, post-upload reset, and live HTTP/MJPEG validation for [`esp32_cam_serial_terminal.ino`](esp32_cam_serial_terminal/esp32_cam_serial_terminal.ino) on the AI Thinker ESP32-CAM (RHYX / GC2145 or OV2640) mounted on an ESP32-CAM-MB (CH340) USB programmer shield.

> **Scope & Profile Note:** This workflow deploys the self-contained HTTP/MJPEG sketch under the unqualified `ble-terminal-camera-v1` (`evidence_kind: "Fixture"`) profile for `./launch.ps1 -BluetoothTerminal -RobotCameraUrl ...`. It does **not** touch `firmware/esp32_camera/*` (Phase 07 authenticated v1 firmware) or Arduino Uno firmware.

## Quick Start

```powershell
# 1. Non-destructive serial & hardware diagnostics (no flash writes)
.\firmware\flash-esp32-cam.ps1 -DiagnoseOnly

# 2. Compile-only verification (no board required; uses safe placeholders if credentials omitted)
.\firmware\flash-esp32-cam.ps1 -CompileOnly

# 3. Full autonomous compile, flash, verify, reset, boot monitor & HTTP/MJPEG validation
$env:LAF_ESP32_WIFI_SSID = "<your-2.4GHz-ssid>"
$env:LAF_ESP32_WIFI_PASSWORD = "<your-wpa2-password>"
.\firmware\flash-esp32-cam.ps1
```

You can also store credentials in an external JSON file outside the Git repository (`{"ssid": "...", "password": "..."}`) and pass `-WifiConfigPath C:\path\outside\repo\wifi.json`, or pass `-WifiSsid` / `-WifiPassword` (which are transferred via transient environment variables and scrubbed from logs and reports).

## Parameters

| Parameter | Default | Description |
| --- | --- | --- |
| `-Port <COMx>` | Auto-detect CH340 | Explicit serial port override (e.g. `COM5`). |
| `-UploadSpeed <int>` | `115200` | Baud rate (`57600`, `115200`, `256000`, `460800`, `512000`, `921600`) with automatic step-down fallback (`-> 115200 -> 57600`). |
| `-DiagnoseOnly` | Off | Runs toolchain, CH340 PnP/driver, port-lock, passive UART0 sniff, and software bootloader probe without writing flash. |
| `-CompileOnly` | Off | Compiles staged sketch for `esp32:esp32:esp32cam` outside Git and verifies `flash_args` offsets/SHA-256. |
| `-SkipValidate` | Off | Flashes, verifies, and monitors boot/camera init without requiring Wi-Fi/HTTP probing. |
| `-WifiSsid <string>` | Env / external / local | Wi-Fi SSID (never committed or logged). |
| `-WifiPassword <string\|SecureString>` | Env / external / local | Wi-Fi password (redacted from all logs and reports). |
| `-WifiConfigPath <path>` | None | External JSON credential file outside the Git repo. |
| `-ManualBootloaderFallback` | Off | Prompts for minimal `IO0` + `RST` press **only** after all software DTR/RTS reset strategies are exhausted. |
| `-LogDir <path>` | `%LOCALAPPDATA%\LostAndFound\esp32-cam-deploy\logs\<utc>` | Structured JSONL (`events.jsonl`), text (`deploy.log`), and raw artifact logs. |
| `-JsonReport <path>` | `<LogDir>\report.json` | Machine-readable redacted deployment summary. |
| `-BootTimeoutSeconds <int>` | `25` | Maximum UART0 boot-monitoring window at `115200` baud. |
| `-AllowFullErase` / `-ConfirmFullErase` | Off | Explicit two-flag opt-in required before `erase-flash` is ever permitted. |

## Exit Codes

| Exit Code | Classification | Meaning & Operator Action |
| --- | --- | --- |
| `0` | `SUCCESS` | All requested stages passed; launch command printed when validated. |
| `10` | `ENV_MISSING` | Missing `arduino-cli`, `esp32:esp32:esp32cam` core, `esptool` v5, Python/`pyserial`, or sketch file. |
| `11` | `PORT_NOT_FOUND_OR_AMBIGUOUS` | No active CH340/COM port or multiple ports found without `-Port`. Check USB data cable. |
| `12` | `PORT_LOCKED` | Port is held open by Arduino IDE Serial Monitor or another serial app. Close the conflicting app. |
| `13` | `COMPILE_FAILED` | Sketch compilation, credential staging, board option check, or `flash_args` check failed. Inspect `compile.log`. |
| `14` | `BOOTLOADER_BLOCKED` | All software DTR/RTS strategies (`default-reset`, `esptool.cfg`, `pyserial`, `57600`/`9600 --no-stub`) produced no ROM sync on an openable CH340 port. |
| `15` | `FLASH_OR_VERIFY_FAILED` | `write-flash` or `verify-flash` failed after baud step-down and retries. Inspect `esptool` trace logs. |
| `16` | `BOOT_OR_POWER_FAULT` | Brownout (`Brownout detector was triggered`), watchdog/panic loop, or chip stuck in `waiting for download`. Use a stable `>= 1 A` 5 V supply. |
| `17` | `CAMERA_INIT_FAILED` | Camera failed initialization (`0x106`, `0x105`, etc.) or PSRAM/JPEG buffer allocation failed. Check ribbon seating and RGB565 config. |
| `18` | `NETWORK_OR_ENDPOINT_FAILED` | Wi-Fi IP timeout or `/`, `/capture`, `:81/stream`, or `Esp32HttpCameraLink` validation failure. |
| `19` | `SAFETY_ABORT` | Refused unconfirmed full-flash erase or unsafe in-repo log/report/config/build path. |

## Hardware & Driver Limitations (AI Thinker ESP32-CAM + ESP32-CAM-MB)

The presence of a WCH CH340 USB-UART bridge does **not** guarantee functional software auto-reset:

1. **PCB `GND/R` Pin Revision:** Some AI Thinker ESP32-CAM boards tie the bottom-row `GND/R` header pin directly to `GND` instead of `EN/RST`, or low-cost ESP32-CAM-MB boards omit the dual-transistor DTR/RTS auto-reset circuit or use a `0.1 uF` `EN` capacitor.
2. **Windows 11 CH340 Driver `3.9.2024.9`:** WCH `ch341ser.inf` (`3.8+`/`3.9`) has documented `SetCommState`/DTR-RTS quirks on Windows 11 with certain boards/clones. The tool logs the exact signed driver version and warns without auto-installing third-party drivers; if needed, obtain an official driver package directly from WCH (`wch-ic.com`).
3. **Evidence-Based Blocking:** When software DTR/RTS toggles (`esptool default-reset`, `esptool.cfg` prolonged timings, direct `pyserial` DTR/RTS pulses, and `57600`/`9600 --no-stub`) yield `0` UART0 ROM bytes on an openable CH340 port, the tool classifies auto-reset as **blocked by hardware** (exit `14`). Re-run with `-ManualBootloaderFallback` (hold `IO0` LOW, tap `RST`, release `IO0`) to flash via `esptool --before no-reset`.
4. **Power Safety:** Never apply `12 V` to the ESP32-CAM or ESP32-CAM-MB (`5 V` regulated input / `3.3 V` logic only). Wi-Fi TX spikes exceed `350 mA`; use a dedicated `>= 1 A` `5 V` supply if brownout resets occur.

## Safety Guarantees

- Credentials are injected only into a temporary staged sketch directory outside Git and deleted in a `finally` block.
- Wi-Fi passwords and SSIDs are redacted from `events.jsonl`, `deploy.log`, `compile.log`, `report.json`, and console output.
- Full-flash erasure (`erase-flash` / `-e`) is never executed unless both `-AllowFullErase` and `-ConfirmFullErase` are passed.
- Passive UART0 monitoring always sets `dtr = False` and `rts = False` **before** calling `serial.open()` to prevent unintended Win32 `SetCommState` resets.

## Verified Hardware Bench Record (2026-12-06 — Ticket #141 Combined Live Bench / OV2640 + RTX 4050 + DirectShow Webcam)

> **Device Evidence Label & Disclosures:** Measurements below were captured on 2026-12-06 with the real OV2640 ESP32-CAM (`192.168.1.152`, `TCP_NODELAY` + boundary/part-header coalesced firmware), real RTX 4050 Laptop GPU (`yoloe-26s-seg.pt`), and real DirectShow laptop webcam (`Integrated Camera`, CPU Hand Landmarker) running concurrently in `ble_terminal` mode (`ble-terminal-camera-v1`). Real launcher startup (`backend.launcher --bluetooth-terminal --robot-camera-url http://192.168.1.152:81/stream`) verified `Backend`, `Storage`, `QualificationProfile`, `RobotVideo`, `Webcam`, and `AI` all reached `Ready`, while `Command` (HC-05 BLE `C6:1F:72:B5:76:EA`) was `Unavailable` because the physical car/HC-05 was unpowered; per operator confirmation ("test cameras only"), the active search bench used a labelled loopback `StubTerminalTransport` solely for the command sink. Wi-Fi credentials were injected transiently outside Git and are absent from all logs and evidence.

- **ESP32-CAM Live Stream & Clock Sync (`TCP_NODELAY` update, pre-search 100-frame link check on `192.168.1.152`):**
  - Initial `/clock`: `41.9 ms`; mid-stream `/clock` resyncs at frame 44 (`90.6 ms`, uncertainty `29,815 µs`) and frame 73 (`95.8 ms`, uncertainty `84,990 µs`).
  - `100` consecutive `640x480` frames in `7.43 s` (`13.46 fps`); `capture_age_bound_ms` `33 ms` min / `84 ms` median / `329 ms` p95 / `454 ms` max (all `<= 500 ms` SM-4).
  - Deploy validator (`validate_camera_endpoints('192.168.1.152')`): `passed: true`, `clock_rtt_min_us: 40,349`, `clock_rtt_median_us: 74,538.0`, `clock_rtt_max_us: 75,385`, `stream_frame_min_bytes: 8,340`, `stream_frame_median_bytes: 8,564.0`, `stream_frame_max_bytes: 8,632`.
- **Combined Concurrent `Searching` Run (`10.01 s`, live ESP32-CAM + RTX 4050 YOLOE + DirectShow Webcam + WebSockets):**
  - **Robot camera VGA (`/video/robot`):** `55` frames (`5.5 fps`), `640x480`, `8,182` bytes (dark static desk scene).
  - **Camera-to-display latency vs SM-4 (`<= 500 ms`):** `capture_age_bound_ms` `51.0` min / `238.0` median / `585.0` p95 / `918.0` max; Pillow JPEG decode `1.02` min / `2.34` median / `3.17` p95 / `12.32` max; total `53.72 ms` min / `239.63 ms` median / `587.43 ms` p95 / `920.03 ms` max (**median meets SM-4 `<= 500 ms`; p95/max tail exceeded `500 ms` under concurrent Wi-Fi + backend load**).
  - **YOLOE at VGA on RTX 4050 (`yoloe-26s-seg.pt`):** `7` exchanges (`0.7 Hz`; `0.5 Hz` distinct observations) in Phase A and `13` exchanges (`1.29 Hz`; `28.21 ms` median / `99.48 ms` max) in Phase B; observed `ai_observation.state == "searching"` on live frames (`candidate_sample: null` on the dark static desk scene).
  - **Laptop webcam under the same load (`/video/webcam`):** `101` frames (`10.09 fps`), `capture_age_bound_ms` `106.0` min / `137.0` median / `160.0` p95 / `261.0` max, total preview latency `139.68 ms` median (`162.38 ms` p95).
- **Recorded-Scene GPU Overlay Lifecycle Replay (`bus.jpg` -> `zidane.jpg` `640x360` via loopback HTTP/MJPEG `/clock` + real RTX 4050 + real DirectShow webcam, NOT live camera pixels):**
  - `19.74–20.74 fps`, `43,027` bytes/frame, YOLOE `21.94 ms` min / `39.86 ms` median / `149.40 ms` max; observed `candidate` (`box={x:374, y:21, width:201, height:339}`, `confidence=0.4485`) -> `candidate_pending` Match Review -> `Reject` -> `Resume` -> `suppressed` (`box={x:374, y:21, width:201, height:339}`, `confidence=0.4485`) concurrently with `10.37 fps` webcam preview.

## Verified Hardware Bench Record (2026-12-06 — Ticket #140 OV2640 Clock Exchange & SM-4 Latency / COM5 — PASSED)

> **Device Evidence Label:** Real ESP32-CAM (`OV2640` + `ESP32-CAM-MB`) hardware measurements below are device deployment evidence, distinct from fixture/simulator checks. `ble_terminal_camera/profile.json` stays labeled `evidence_kind: "Fixture"`.

- **Compilation & Flash (`esp32:esp32:esp32cam`):** Staged compilation outside Git succeeded (`1,047,984` bytes / `3,145,728` max, app SHA-256 `d189eb3f1853d2599c5131cc4762b8e66db12d1abb058f56626243b82d8d85a0`, `psram_enabled: true`). Flashed and verified on `COM5` (`esptool_default_reset` -> `esptool_run_hard_reset`, IP `192.168.1.152`, `psram_found: true`, `camera_sensor_pid: 0x0026`).
- **Wi-Fi `/clock` Exchange (40 consecutive samples on `192.168.1.152:80/clock`):**
  - HTTP round-trip (`received_us - sent_us` after TCP connect): `29,747` µs min / `74,848.0` µs median / `119,894` µs p95 / `134,724` µs max.
  - Camera processing time (`camera_tx_us - camera_rx_us`): `23`–`27` µs (`23.0` µs median).
  - Clock offset uncertainty (`high - low` incl. drift guard): `29,787` µs min / `74,978.0` µs median / `120,115` µs p95 / `134,975` µs max.
  - Total TCP connect + HTTP `/clock` duration: `43,629` µs min / `93,221.0` µs median / `146,237` µs p95 / `170,342` µs max (validator 5-probe burst observed up to `285,103` µs).
  - Calibrated non-qualified profile values from evidence: `camera_sync_max_rtt_us: 350000`, `clock_uncertainty_limit_us: 350000`, `camera_sync_interval_ms: 5000`.
- **Live `:81/stream` VGA Acquisition Age & SM-4 Latency (50 consecutive `640x480` frames via `Esp32HttpCameraLink` + Pillow decode):**
  - Stream rate: `19.02` fps (`8,156` bytes across static scene; validator 5-frame burst `9,701`–`9,824` bytes at `10.23` fps).
  - Conservative `capture_age_bound_ms` (capture + Wi-Fi + uncertainty): `41` ms min / `98.0` ms median / `242` ms p95 / `282` ms max.
  - JPEG decode time: `1.08` ms min / `2.35` ms median / `3.0` ms p95 / `75.99` ms max.
  - Total camera-to-display bound (`capture_age_bound_ms + decode_ms`): `43.14` ms min / `104.17` ms median / `244.15` ms p95 / `284.13` ms max — all 50 frames within **SM-4 (`<= 500 ms`)**.
- **Deploy Validator (`validate_camera_endpoints('192.168.1.152')`):** `passed: true` (`index_ok`, `capture_ok`, `stream_ok`, `clock_ok`, `backend_link_ok` all `true`).

## Verified Hardware Bench Record (2026-12-06 — Ticket #137 OV2640 Hardware-JPEG VGA / COM5 — PASSED)

> **Device Evidence Label:** Real ESP32-CAM (`OV2640` + `ESP32-CAM-MB`) hardware measurements below are device deployment evidence, distinct from fixture/simulator checks. Wi-Fi credentials were injected transiently outside Git and redacted from all logs and reports.

- **Target Host & Toolchain:** Windows 11 Pro, `arduino-cli` `1.6.0`, `esp32:esp32` `3.3.13`, `esptool` `5.3.1`, `.local-runtime\venv\Scripts\python.exe` (`Python 3.11.14`, `pyserial 3.5`).
- **Discovered Programmer & Driver:** `USB-SERIAL CH340 (COM5)` (`USB\VID_1A86&PID_7523\5&5E7D000&0&5`, `Status=OK`, `ConfigManagerErrorCode=0`), signed WCH driver `ch341ser.inf` (`oem115.inf`, `wch.cn`, `3.9.2024.9`).
- **Target Chip & MAC:** `ESP32-D0WD-V3 (revision v3.1)`, `40MHz` crystal, MAC `84:1f:e8:69:58:e4`.
- **Compilation (`esp32:esp32:esp32cam`):** Staged compilation succeeded outside Git (`1,046,816` bytes / `3,145,728` max, `dio`, `80m`, `4MB`, `-DBOARD_HAS_PSRAM`, AI Thinker GPIO pins verified, app SHA-256 `51b8a403fa60b2b8600828c3fb92fffb3f59b13c7af9fbb6c7bec151f6aa6fc3`, `credential_source: environment`).
- **Flash & Post-Upload Boot (`esptool_default_reset` → `esptool_run_hard_reset`):** Synced, flashed, and verified across all 4 segments at `115200` baud; booted cleanly into normal SPI flash boot (`psram_found: true`, `camera_sensor_pid: 0x0026`, `JPEG_QUALITY = 14`, `FRAMESIZE_VGA`, `fb_count = 2`, `CAMERA_GRAB_LATEST`, zero brownout/WDT loops, Wi-Fi IP `192.168.1.152`).
- **Live Wi-Fi HTTP/MJPEG & Backend SOF Validation (`Exit 0` / `SUCCESS`):**
  - `GET http://192.168.1.152/` → HTTP `200`, `text/html`, reported sensor PID, `640x480`, quality `14`, PSRAM `yes`, and 32-hex boot ID (`index_ok: true`).
  - `GET http://192.168.1.152/capture` → HTTP `200`, `image/jpeg`, `12,868` bytes, `640x480` (`capture_ok: true`).
  - `GET http://192.168.1.152:81/stream` → HTTP `200`, `multipart/x-mixed-replace`, `5` verified `640x480` frames, measured `16.0` fps, frame bytes `12,727` min / `12,911.0` median / `12,970` max (well under the `131,072`-byte total frame envelope limit; `stream_ok: true`).
  - `backend.app.esp32_http_camera.Esp32HttpCameraLink` → admitted live `640x480` VGA frame via bounded JPEG SOF validation (`backend_link_ok: true`).

## Verified Hardware Bench Record (2026-12-05 — OV2640 + ESP32-CAM-MB / COM8 — PASSED)

- **Target Host & Toolchain:** Windows 11 Pro, `arduino-cli` `1.6.0`, `esp32:esp32` `3.3.13`, `esptool` `5.3.1`, `.local-runtime\venv\Scripts\python.exe` (`Python 3.11.14`, `pyserial 3.5`).
- **Discovered Programmer & Driver:** `USB-SERIAL CH340 (COM8)` (`USB\VID_1A86&PID_7523\5&5E7D000&0&1`, `Status=OK`, `ConfigManagerErrorCode=0`), signed WCH driver `ch341ser.inf` (`oem115.inf`, `wch.cn`, `3.9.2024.9`).
- **Target Chip & MAC:** `ESP32-D0WD-V3 (revision v3.1)`, `40MHz` crystal, MAC `84:1f:e8:69:58:e4`.
- **Compilation (`esp32:esp32:esp32cam`):** Staged compilation succeeded cleanly outside Git (`1,057,024` bytes / `3,145,728` max, `dio`, `80m`, `4MB`, `-DBOARD_HAS_PSRAM`, AI Thinker GPIO pins verified, `0x1000` / `0x8000` / `0xe000` / `0x10000` segments extracted from `flash_args`, app SHA-256 `6e7300a8eaec958a707c699546376f68a77438734b0ffe6eaf9e071c7ef9af6b`, zero Wi-Fi credentials logged).
- **Zero-Button Bootloader, Flash & Explicit Verification:** `esptool_default_reset` (`--before default-reset`) synced at `115200` baud with zero manual button presses; `write-flash` wrote all 4 segments at `115200` baud, and explicit `verify-flash` (`--before no-reset`) passed with `Verification successful (digest matched)` across all 4 segments (`0` mismatches).
- **Automatic Post-Upload Reset & Boot Monitor:** `esptool_run_hard_reset` booted cleanly into normal SPI flash boot (confirmed `boot:0x13` in liveness probe and `ESP32-CAM Serial Terminal HTTP/MJPEG starting...`, zero brownout/WDT loops), detecting `PSRAM: yes`, `Camera sensor PID: 0x0026` (OV2640), Wi-Fi IPv4 `192.168.1.152`, and started HTTP/MJPEG servers.
- **Live Wi-Fi HTTP/MJPEG & Backend Validation (`Exit 0` / `SUCCESS`):**
  - `GET http://192.168.1.152/` → HTTP `200`, `text/html` (`index_ok: true`)
  - `GET http://192.168.1.152/capture` → HTTP `200`, `image/jpeg`, `12,237` bytes, `320x240` (`capture_ok: true`)
  - `GET http://192.168.1.152:81/stream` → HTTP `200`, `multipart/x-mixed-replace`, `2` valid frames (`stream_ok: true`)
  - `backend.app.esp32_http_camera.Esp32HttpCameraLink` → connected and decoded live `320x240` frame (`backend_link_ok: true`)
- **Verified Launch Command:** `./launch.ps1 -BluetoothTerminal -RobotCameraUrl http://192.168.1.152:81/stream`

## Verified Hardware Bench Record (2026-12-05 — Initial Board / COM8 — Hardware Blocked)

- **Target Host & Toolchain:** Windows 11 Pro, `arduino-cli` `1.6.0`, `esp32:esp32` `3.3.13`, `esptool` `5.3.1`, `.local-runtime\venv\Scripts\python.exe` (`Python 3.11.14`, `pyserial 3.5`).
- **Discovered Programmer & Driver:** `USB-SERIAL CH340 (COM8)` (`USB\VID_1A86&PID_7523\5&5E7D000&0&1`, `Status=OK`, `ConfigManagerErrorCode=0`), signed WCH driver `ch341ser.inf` (`oem115.inf`, `wch.cn`, `3.9.2024.9`).
- **Compilation (`esp32:esp32:esp32cam`):** `-CompileOnly` and full staged compilation both succeeded cleanly outside Git (`1,057,024` bytes / `3,145,728` max, `dio`, `80m`, `4MB`, `-DBOARD_HAS_PSRAM`, AI Thinker GPIO pins verified, `0x1000` / `0x8000` / `0xe000` / `0x10000` segments extracted from `flash_args`, app SHA-256 `b9600f59c2e68396f99477ef92b3540af34df8f67f9754280d4f3a39b75b19c0`, zero Wi-Fi credentials logged).
- **Normal-Reset UART0 Liveness & Software Bootloader Status (Blocked by Hardware):** Passive UART0 sniff (`dtr=False, rts=False`) opened cleanly (`0` bytes). Normal-reset UART0 liveness probe (`D0|R1|W0.1|R0`) returned `0` bytes at both `115200` and `74880` baud (`classification="silent"`, `line_control_errors=[]`). Across `esptool_default_reset`, six `esptool.cfg` `custom_reset_sequence` profiles (`delay_025`, `fast_005`, `r0_d1_order`, `prolonged_050`, `slow_100`, `ch340_both_assert`), `esptool --before usb-reset --connect-attempts 8`, six direct `pyserial` sequences, six Win32 `SetCommState` (`DCB.fDtrControl` / `DCB.fRtsControl`) atomic sequences (plus an exhaustive 12-transition `SetCommState` sweep at `115200` and `74880`), and `esptool` `57600`/`9600` `--no-stub --trace --connect-attempts 8`, `COM8` received `0` UART0 bytes (`Failed to connect to ESP32: No serial data received.`, exit `14` `BOOTLOADER_BLOCKED`).
- **Unperformed Hardware Stages (Blocked on Electrical Auto-Reset / UART0 Liveness):** Live `write-flash`, `verify-flash`, post-upload reset, boot-log camera init, and live device Wi-Fi HTTP/MJPEG probing could not execute zero-button over USB because the connected ESP32-CAM + ESP32-CAM-MB assembly produced `0` UART0 bytes across both normal-reset and download-reset probes (consistent with `GND/R` tied to `GND` instead of `EN`, missing/unconnected `RTS -> EN` reset path, or UART0/seating fault).

## Verified Hardware Bench Record (2026-12-04)

- **Target Host & Toolchain:** Windows 11 Pro (`10.0.26300`), PowerShell `5.1` & `7.7.0`, `arduino-cli` `1.6.0`, `esp32:esp32` `3.3.13`, `esptool` `5.3.1`, `.local-runtime\venv\Scripts\python.exe` (`Python 3.11.14`, `pyserial 3.5`).
- **Discovered Programmer & Driver:** `USB-SERIAL CH340 (COM5)` (`USB\VID_1A86&PID_7523\5&5E7D000&0&5`, `Status=OK`, `ConfigManagerErrorCode=0`), signed WCH driver `ch341ser.inf` (`oem115.inf`, `wch.cn`, `3.9.2024.9`).
- **Compilation (`esp32:esp32:esp32cam`):** `-CompileOnly` and full staged compilation both succeeded cleanly outside Git (`1,056,224` bytes / `3,145,728` max, `dio`, `80m`, `4MB`, `-DBOARD_HAS_PSRAM`, AI Thinker GPIO pins verified, `0x1000` / `0x8000` / `0xe000` / `0x10000` segments extracted from `flash_args`, app SHA-256 `1287be6ab5685b130f17031df2d0da6fa849d21d0541a8878154f77497d0c594`, zero Wi-Fi credentials logged).
- **Software Bootloader Entry Status (Blocked by Hardware):** Passive UART0 sniff (`dtr=False, rts=False`) opened cleanly (`0` bytes). Across `esptool_default_reset`, four `esptool.cfg` `custom_reset_sequence` / `reset_delay` profiles (`0.25s`–`1.00s` and `both_assert`), four direct `pyserial` DTR/RTS pulse sequences, and `esptool --baud 57600 --no-stub --trace`, `COM5` transmitted `46`-byte `SYNC (0x08)` frames and received `0` UART0 ROM bytes (`Failed to connect to ESP32: No serial data received.`, exit `14` `BOOTLOADER_BLOCKED`).
- **Unperformed Hardware Stages (Blocked on Auto-Reset / Physical `IO0`+`RST`):** Live `write-flash`, `verify-flash`, post-upload reset, boot-log camera init (`0x2145`), and live device Wi-Fi HTTP/MJPEG probing could not execute autonomously over USB without physical `IO0`+`RST` actuation (`-ManualBootloaderFallback`) or a board/shield with wired `EN` auto-reset (`GND/R` → `EN`).
