# Prototype: photo matching + gesture driving server

**PROTOTYPE — unqualified Fixture.** It makes no SM-2 or device-qualification claim. It is not part of the
production app and must not run at the same time as the real backend: both would open the same webcam
and HC-05.

One local server (`127.0.0.1:8765`) that:

1. matches a reference photo (YOLOE visual prompt: photo + drawn box) against the ESP32-CAM MJPEG stream,
2. drives the car from laptop-webcam finger gestures (MediaPipe) over HC-05 BLE as ASCII `F/B/L/R/S`,
3. stops the car on a match and waits for a human **Confirm** or **Reject**. The AI only suggests.

Gestures: show **0** (neutral) first, then hold **1** forward, **2** backward, **3** left, **4** right.
5 fingers, no hand, two hands or an unclear pose stop the car. Driving works only while a search is running.
After pause, resume, a match, a reject or an emergency stop you must show 0 again before moving.

## Run

One command, from the repository root. `run.ps1` checks the runtime, models, ports and camera, starts the
server in this terminal and opens the browser when it is ready (default port 8766):

```powershell
# Simulated car, real webcam and ESP32-CAM
.\prototypes\camera_object_detection\run.ps1 -CameraUrl http://<esp32-ip>

# Real car (HC-05 BLE FFE0/FFE1 -> firmware/uno_serial_terminal); wheels off the ground for the first test
.\prototypes\camera_object_detection\run.ps1 -CameraUrl http://<esp32-ip> -RealCar

# Unit tests only (no hardware)
.\prototypes\camera_object_detection\run.ps1 -Test
```

Other launcher options: `-Port`, `-NoWebcam`, `-BleAddress`, `-NoBrowser`, `-DryRun`, and
`-StopOldPrototype` (stops an older prototype server still listening on 8765). The launcher never stops
anything else.

To run the server directly instead:

```powershell
.\.local-runtime\venv\Scripts\python.exe prototypes\camera_object_detection\server.py --sim-car --camera-url http://<esp32-ip>
```

Open <http://127.0.0.1:8765> (or the `--port` you chose). `--camera-url` takes the camera base URL (the stream is read from
`:81/stream`, served by `firmware/esp32_cam_serial_terminal`) or an explicit stream URL.
Other options: `--ble-address`, `--ble-name`, `--webcam-path`, `--no-webcam`, `--model`, `--match-conf`,
`--consecutive`, `--port`.

Emergency stop is the red button or the **Space** bar. Closing the server sends a final `S`.

## Layout

| File | Purpose |
|---|---|
| `server.py` | HTTP server, YOLOE engine, wiring |
| `camera_stream.py` | ESP32 MJPEG reader (newest frame only, reconnects) |
| `gesture_drive.py` | Neutral-first drive gate, webcam driver thread, simulated car |
| `target_search.py` | Search state machine (idle / searching / paused / candidate / found) and detection loop |
| `lan.py` | LAN-only URL validation |
| `index.html` | UI |

Reused from `backend/app` (imported, not copied): `webcam`, `gestures`, `motion`, `ble_terminal_link`.

## Tests

```powershell
.\.local-runtime\venv\Scripts\python.exe -m pytest prototypes\camera_object_detection\tests -q
```

The tests use fakes and need no GPU, webcam or Bluetooth hardware.
