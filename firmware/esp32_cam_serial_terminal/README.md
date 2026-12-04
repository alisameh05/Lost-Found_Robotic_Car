# ESP32-CAM Arduino IDE Sketch (`esp32_cam_serial_terminal`)

Self-contained Arduino IDE sketch for the AI Thinker ESP32-CAM (RHYX / GC2145 and OV2640) used with Lost & Found's `ble_terminal` mode (`./launch.ps1 -BluetoothTerminal -RobotCameraUrl <url>`).

> **Note:** This sketch provides live local HTTP/MJPEG video under the unqualified `ble-terminal-camera-v1` (`evidence_kind: "Fixture"`) profile. It does **not** establish SM-2 or SM-4 Device qualification.

## Automated One-Command Deployment (Recommended on Windows)

Use [`firmware/flash-esp32-cam.ps1`](../flash-esp32-cam.ps1) for automated CH340/COM discovery, serial diagnostics, credential-safe external compilation, bootloader entry, verified flashing (`verify-flash`), post-upload boot monitoring, and live HTTP/MJPEG endpoint verification:

```powershell
.\firmware\flash-esp32-cam.ps1 -DiagnoseOnly
.\firmware\flash-esp32-cam.ps1
```

See [ESP32_CAM_DEPLOYMENT.md](../ESP32_CAM_DEPLOYMENT.md) for parameters, exit codes, `-ManualBootloaderFallback`, and hardware auto-reset diagnostics.

## Arduino IDE Board Settings (Manual Alternative)

1. Open [esp32_cam_serial_terminal.ino](esp32_cam_serial_terminal.ino) in Arduino IDE.
2. Edit `WIFI_SSID` and `WIFI_PASSWORD` at the top of the sketch (do not commit real credentials).
3. Select the following board options under **Tools**:
   - **Board**: `AI Thinker ESP32-CAM`
   - **Partition Scheme**: `Huge APP (3MB No OTA/1MB SPIFFS)`
   - **Upload Speed / Serial Monitor Baud**: `115200`
4. Connect `GPIO 0` to `GND` for flashing, upload, then remove the `GPIO 0` jumper and press `RESET`.

## Power Supply and Brownout Guidance

ESP32-CAM Wi-Fi TX bursts can draw >350 mA spikes and trigger `Brownout detector was triggered` resets if powered from a weak USB-UART adapter's 3.3 V / 5 V pin or a noisy shared motor-driver rail.

- Power the ESP32-CAM through a dedicated, stable **5 V** supply on the `5V` and `GND` pins (rated >= 1 A with short leads).
- Share a common ground between the ESP32-CAM supply and programmer only while flashing.

## Endpoints and `CameraWebServer` Compatibility

Once connected to Wi-Fi, the Serial Monitor (`115200` baud) prints the detected sensor PID, assigned IPv4 address, endpoints, and exact launch command:

- `http://<ip>/` — Minimal HTML live preview page for instant browser verification.
- `http://<ip>/capture` — Single fresh `image/jpeg` frame (`Content-Length`, `Cache-Control: no-store`).
- `http://<ip>:81/stream` — Continuous MJPEG stream (`multipart/x-mixed-replace; boundary=frame`, `Cache-Control: no-store`).

### Built-in Arduino IDE `CameraWebServer` compatibility

The backend adapter (`backend/app/esp32_http_camera.py`) is also compatible with Arduino IDE's built-in **File → Examples → ESP32 → Camera → CameraWebServer** sketch (configured for `CAMERA_MODEL_AI_THINKER` / `PIXFORMAT_RGB565` on GC2145 boards):

- Both `http://<ip>/capture` and `http://<ip>:81/stream` (including chunked `Transfer-Encoding: chunked` MJPEG parts) are supported.
- Launch with either endpoint:
  ```powershell
  ./launch.ps1 -BluetoothTerminal -RobotCameraUrl http://<esp32-ip>:81/stream
  ```
  or for single-frame polling:
  ```powershell
  ./launch.ps1 -BluetoothTerminal -RobotCameraUrl http://<esp32-ip>/capture
  ```
