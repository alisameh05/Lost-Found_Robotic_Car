# Windows webcam gestures

`local-gestures-v1` runs OpenCV and MediaPipe in the local backend. The robot video, command sink, matching readiness and Controller input are simulated. Use the simulated command sink for pose and recovery checks.

## Set up and select the camera

From the repository root, run `./experiments/vision/setup.ps1` once to cache the hash-locked Windows x64 Python 3.11.14 dependencies and provision the assets. Rerun it with `-Offline` to install from the wheel cache. The adapter verifies the exact Hand Landmarker asset size and SHA-256 from the [asset manifest](../experiments/vision/assets.json) before loading it from memory. It checks MediaPipe 0.10.32, OpenCV contrib 4.11.0.86, NumPy 1.26.4 and the DirectShow enumerator 1.4.0. See the [dependency notices](../experiments/vision/NOTICES.md).

```powershell
$visionPython = (Resolve-Path '.local-runtime/venv/Scripts/python.exe').Path
& $visionPython -c 'from backend.app.webcam import directshow_devices; [print(i, name, path) for i, name, path in directshow_devices()]'
$env:LAF_SIMULATION_PROFILE = 'local-gestures-v1'
$env:LAF_GESTURE_ASSETS = (Resolve-Path '.local-runtime/assets').Path
$env:LAF_WEBCAM_DEVICE_PATH = '<exact DirectShow path for the selected camera>'
& $visionPython -m backend.app
```

Copy the path printed after the camera name. Restart the backend to change selection. The adapter resolves the exact path on each open and verifies the backend and selection again after opening. A missing or ambiguous selection, unreadable frame, or missing recognizer leaves Gestures unavailable. Controller can still Start when its shared prerequisites are met.

Open a saved Lost object's Search Setup in records mode. Select Gestures, acquire control, then Start Search. The Live Search Workspace shows the mirrored protected preview with the recognized count and direction or pose feedback. Motion permission is a separate indicator. For a direction, show a stable closed fist, then hold 1, 2, 3 or 4 fingers for forward, backward, left or right. Face the camera with the whole hand visible. Count the thumb. Release to a valid fist before applying another direction. Emergency Stop remains reachable during recovery.

## T4 profile v1

| Setting | Value and behavior |
| --- | --- |
| Selected capture | Integrated Camera, USB VID `04F2` and PID `B7B9`, DirectShow index 0 on the test laptop. Exact instance path supplied in local configuration. Request 640 × 480 BGR at 30 fps and reject frames with an unexpected size or format. |
| Recognition | Local CPU Hand Landmarker in IMAGE mode with room for two hands. Detection and presence thresholds are 0.50 so a second detected hand rejects the pose. Require one hand and a Left/Right classification score of at least 0.70. Treat reported per-point presence or visibility below 0.50 as unclear. This pinned model can leave those scores unset. |
| Pose | Use all 21 image landmarks. Require them within the inner 95% of the image, a wrist-to-middle-joint distance of at least 32 px and a projected area of at least 0.45 times that distance squared. The thumb uses the index-to-pinky palm axis. The other fingers use joint extension, curl and palm direction. Border, edge-on and ambiguous geometry produce no valid count. Orientation and hand size affect useful recognition range. |
| Stability | Continuously observe the same handedness and same extended-finger set for at least 60 ms for zero and 90 ms for a direction. Adjacent recognized acquisitions must arrive within 200 ms. The smaller palm scale must be at least 60% of the larger, and the palm center must move at most 70% of the smaller scale between frames. A gap, pose change, ambiguous result, or 5 fingers clears the held direction immediately. A direction settling after a valid zero preserves only that neutral step. |
| Freshness | Local profile uses a 240 ms capture/recognition deadline and polls results every 15 ms. Acquisition age starts before the blocking read. A slow first frame is discarded without reopening the device. Capture restart or acquisition timeout invalidates the previous stream epoch. The coordinator rejects old scope and repeated samples, and the independent command sink expires after 220 ms without renewal. |
| Preview | Raw BGR frames go to recognition. A separate encoder flips a copy horizontally and draws feedback for the corresponding frame. Only bounded latest frames are retained. The existing protected webcam WebSocket carries JPEG with v1 frame metadata. The browser displays those pixels without changing the recognition or direction mapping. |

## Verification

The selected Windows laptop camera returned 640 × 480 frames through DirectShow on two independent opens. With 45 warmed sequential observations and no operator poses, camera reads took 79.5 ms median and 97.6 ms maximum. CPU landmark processing took 16.1 ms median and 30.0 ms maximum. JPEG encoding took 1.1 ms median and 2.1 ms maximum. The first frame took 1.91–2.34 seconds including device setup. These observations informed the local profile deadline. Lighting, native buffering and concurrent workloads can change latency.

```powershell
$env:LAF_TEST_GESTURE_ASSETS = (Resolve-Path '.local-runtime/assets').Path
& $visionPython -m pytest backend/tests/test_gestures.py backend/tests/test_webcam.py backend/tests/test_motion_process.py -q
$env:LAF_TEST_PYTHON = $visionPython
$env:LAF_TEST_WEBCAM_DEVICE_PATH = $env:LAF_WEBCAM_DEVICE_PATH
Push-Location frontend
node node_modules/next/dist/bin/next build
node node_modules/@playwright/test/cli.js test e2e/records.spec.ts --workers=1 -g 'selected webcam|selected Windows webcam'
Pop-Location
```

Recorded-image checks exercise the pinned landmarker with both original and reflected single-hand images, a two-hand image, and a no-hand frame. The replay covers both handedness labels, thumb, counts 0–5, orientation, partial and ambiguous input, sample ordering, four directions, stop on transition and release, independent capture and recognition loss, recovery, and Controller isolation. Pose mapping, partial occlusion, end-to-end responsiveness with an operator and a real device disconnect/reconnect still need a hands-on pass on the selected webcam. Reopening a capture and injecting loss during replay are separate observations.

### Real-laptop device evidence under concurrent VGA video and YOLOE load

Measured on 2026-12-06 on the test laptop (`Integrated Camera`, USB VID `04F2` PID `B7B9`, DirectShow index 0; CPU Hand Landmarker; RTX 4050 Laptop GPU running `yoloe-26s-seg.pt` on 640 × 480 JPEG frames at 28.5 ms median / 44.3 ms p95 alongside concurrent 640 × 480 JPEG decode). Motion commands used the in-process `FixtureCommandSink` rather than physical robot hardware.

- **Real DirectShow webcam capture + CPU Hand Landmarker (`ble-terminal-camera-v1`, 500 ms deadline):**
  - Startup to `recognition_ready()`: `2.78 s`
  - Webcam capture rate: `10.2 fps` (`51` frames in `5.00 s`; DirectShow `read()` `96.4 ms` median, `112.2 ms` p95, `114.6 ms` max)
  - Hand Landmarker inference rate (empty room / no hand at camera pace): `10.0/s` (`17.0 ms` median, `36.1 ms` p95, `46.5 ms` max)
  - Preview rate and latency: `10.0 fps` (`encode_preview` `1.1 ms` median, `3.1 ms` max); capture-to-poll preview latency `125.0 ms` median, `156.0 ms` p95/max
  - Finger-count-to-drive-intent latency on the 10 fps real camera (with injected hand poses after real landmarker inference): `0`-finger neutral (`Arming`) `203–218 ms`, `1`-finger `forward` (`Armed`) `188–204 ms`, `5`-finger stop (`Disarmed`) `93–94 ms` across 3 trials.
- **CPU Hand Landmarker with hands in frame under the same concurrent YOLOE + VGA decode load:**
  - Single hand (`right_hands.jpg` crop, `local-gestures-v1`, 240 ms deadline): `26.5–31.0 ms` median, `33.1–39.1 ms` p95 (with a cold XNNPACK first-call spike of `251.5 ms` safely discarded by the freshness deadline). Two hands (`right_hands.jpg`): `37.3 ms` median, `45.0 ms` p95, `47.4 ms` max.
  - At `30 fps` (`33 ms` capture pacing) with real single-hand `open_hand_landmarker` inference, finger-count-to-drive-intent latencies were `63–110 ms` to neutral (`Arming`), `125–141 ms` to `forward` (`Armed`), and `31–47 ms` to `5`-finger stop (`Disarmed`) across 3 trials without recognition starvation.
- **DirectShow contention and release observation:**
  - On Windows 11, opening a second `cv2.VideoCapture(0, cv2.CAP_DSHOW)` in the same process succeeded (`1.16 s`) via Windows Camera Frame Server multiplexing, whereas closing `Webcam` before the 200 ms join timeout elapsed caused the next immediate `open_windows_camera` open to stall for `13.67 s`. Raising `Webcam.close()` thread join timeout to `max(1.0, deadline + 0.5)` allows in-flight DirectShow reads and `release()` to complete before returning.
  - Simulated disconnect/busy `OSError` injection and recovery at the `Webcam` + `Realtime` seam verified `Webcam` readiness and `can_start.Gestures` transitions (`Unavailable`/`False` -> `Ready`/`True` -> `Unavailable`/`False` -> `Ready`/`True`) without restarting the backend while keeping `can_start.Controller` unaffected. Physical USB unplug/replug of the laptop's integrated camera was not triggered physically.
- **Combined `ble_terminal` live ESP32-CAM (`640x480`) + RTX 4050 YOLOE + DirectShow webcam bench (2026-12-06 — Ticket #141, with loopback `StubTerminalTransport` only for unpowered HC-05 BLE):**
  - Across two `10 s` live `Searching` runs (`5.5 fps` and `1.39 fps` ESP32-CAM video + active RTX 4050 `yoloe-26s-seg.pt`), `/video/webcam` sustained `10.09 fps` (`101` frames, `capture_age_bound_ms` `137.0 ms` median / `160.0 ms` p95 / `261.0 ms` max; total preview latency `139.68 ms` median / `162.38 ms` p95) and `10.03 fps` (`101` frames, `138.17 ms` median total preview latency) with `Webcam` readiness remaining `Ready` throughout.
  - Across a concurrent `19.74 fps` `640x480` loopback HTTP/MJPEG + `19.24 Hz` RTX 4050 YOLOE run, `/video/webcam` sustained `10.12 fps` (`102` frames, `135.44 ms` median total preview latency).
