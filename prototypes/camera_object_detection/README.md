# PROTOTYPE — unqualified Fixture: ESP32-CAM detection + webcam gesture signals

> **PROTOTYPE — unqualified Fixture (no device or SM-2 qualification claimed).**
> A standalone bench tool on real hardware. It is not the product backend or frontend, and it has
> no simulated camera, car or gesture mode. Tab 1 adds wireless HC-05 BLE car control (`W/A/S/D/X`)
> and advisory HC-SR04 telemetry; Tab 2 remains display-only.

A local two-tab server on `http://127.0.0.1:8765`. It runs **strictly offline** and loads only
the repository-provisioned model files.

| Tab | Hardware | What it does |
| --- | --- | --- |
| **1 · ESP32-CAM + YOLOE** | ESP32-CAM (OV2640) on the LAN (`:81/stream` MJPEG and `/capture`) + Arduino Uno car via HC-05 BLE (`FFE0/FFE1`) & HC-SR04 ultrasonic | **Detects objects with their class names as soon as the tab starts**: a default list of the 80 everyday COCO classes plus common lost items (keys, wallet, glasses, earbuds, headphones, wristwatch, charger, id card, …). Edit the comma-separated list and press **Detect these classes** for any names you like. Optional **teach by example**: grab a frame or upload a JPEG/PNG, name a class, drag a tight box around it (up to 20 boxes, 10 classes), then **Set Classes from boxes**. Choose `yoloe-26s-seg.pt` (default) or `yoloe-26n-seg.pt` and a confidence (default `0.25`). Live detections are drawn in a per-class colour with the class name and confidence, plus camera FPS, inference FPS, latency and device. A hint shows the best scores in the latest frame, also below the threshold (for example `keys 0.18 below 0.25`). **Wireless Car (`W/A/S/D/X`) & Ultrasonic:** hold `W`/`A`/`S`/`D` (or press-and-hold the on-screen buttons) to drive wirelessly over HC-05 BLE GATT (`FFE0/FFE1`), release to stop (`X`), or hit `Space`/`X`/tab-switch/blur for immediate stop (`X`). Live `HC-SR04` distance (`D:<mm>mm` / `D:ERR(...)`) is shown as **advisory only — never stops motors**. Upload `prototypes/p/p.ino` manually to the Arduino Uno via Arduino IDE. |
| **2 · Webcam gesture signals** | Laptop DirectShow webcam | Hand Landmarker (`hand_landmarker.task`) + `backend.app.gestures` emit stabilized signals: 1 finger → `1`, 2 → `2`, 3 → `3`, 4 → `4`; fist, 5 fingers, no hand, two hands, an unclear/border pose or a pose still stabilizing → `0` / STOP. Mirrored preview, signal cards and a live SSE event log. |

Only the **active** tab's camera and inference loop run. `POST /api/tab` stops the other tab first:
leaving Tab 1 closes the ESP32-CAM stream connection and frees the YOLOE model (GPU memory).
Leaving Tab 2 joins the DirectShow capture and recognition threads with a 2 s timeout (at least
1.5 s per `backend/GESTURES.md`) and emits a final `0` / STOP. The Tab 1 classes are kept and
re-encoded when you come back.

## Run

Prerequisite: the shared runtime from `.\experiments\vision\setup.ps1`, which provides
`.local-runtime\venv` and `.local-runtime\assets`.

```powershell
.\prototypes\camera_object_detection\run.ps1 -CameraUrl http://192.168.1.152
```

| Option | Meaning |
| --- | --- |
| `-CameraUrl` | ESP32-CAM base URL (`http://<ip>`) or explicit stream URL (`http://<ip>:81/stream`). Must be plain `http://` on a private, loopback or link-local address. |
| `-Port` | Local port (default `8765`). |
| `-WebcamPath` | Exact DirectShow device path. Default: the single camera, or the only "Integrated" one. |
| `-DefaultTab` | `vision` (default) or `gestures`. |
| `-BleAddress` | Optional HC-05 BLE MAC address (overrides `-BleName` / `LAF_BLE_TERMINAL_ADDRESS`). |
| `-BleName` | Paired HC-05 BLE device name (default `HC-05`, env `LAF_BLE_TERMINAL_NAME`). |
| `-NoCar` | Disable wireless HC-05 BLE car control. |
| `-NoBrowser` | Do not open the browser. |
| `-Test` | Run the hardware-free unit tests and `ruff check`, then exit. |
| `-DryRun` | Validate the runtime and model files and print the server command, without starting it. |

Stop with `Ctrl+C` or `SIGTERM`; the active camera and inference loop are stopped and released, and `X` is sent to stop the car.
Do not run this at the same time as the real backend (both would open the same webcam or HC-05 BLE link).

## Strictly local models

| File | Bytes | SHA-256 |
| --- | --- | --- |
| `yoloe-26s-seg.pt` (default) | 31,072,171 | `48f24206bc8680d60cbbfa296b0140da849669b9515058b72f5a945142df0654` |
| `yoloe-26n-seg.pt` (optional) | 11,710,443 | `1741c1f8da3cea47e2c01829c334a50dc0b9bbd05e685b90a3ce84fae32c8c1b` |
| `hand_landmarker.task` | 7,819,105 | `fbc2a30080c3c557093b5ddfc334698132eb341044ccee322ccf8bcf3607cde1` |
| `mobileclip2_b.ts` (class names) | 253,794,476 | `35d7f213e4d75f38514e4656ad3cb91158bd33e3805d8ac349f23b186f66982f` |
| `bpe_simple_vocab_16e6.txt.gz` (class names) | 1,356,917 | `924691ac288e54409236115652ad4aa250f48203de50a9e4722a6ecd48d6804a` |

The last two are not provided by `experimentsision\setup.ps1`. Provision them once (the only
network step; everything afterwards is offline), then check the hashes against the table:

```powershell
curl.exe -fL -o .local-runtimessets\mobileclip2_b.ts https://github.com/ultralytics/assets/releases/download/v8.4.0/mobileclip2_b.ts
curl.exe -fL -o .local-runtimessetspe_simple_vocab_16e6.txt.gz https://raw.githubusercontent.com/openai/CLIP/main/clip/bpe_simple_vocab_16e6.txt.gz
```

Without them Tab 1 still works, but only by example (named boxes).

- `run.ps1` and the server both check exact size and SHA-256 before anything is loaded. A model
  that fails is not selectable.
- `YOLO_OFFLINE=true` and `YOLO_AUTOINSTALL=false` are set before Ultralytics is imported.
- Model loading and inference run under a per-thread network-denial audit hook. A model that tries
  to connect is refused.
- The YOLOE-26 checkpoints have **no built-in vocabulary**; classes always come from a prompt:
  - **By name** (default): `clip_tokenizer.py` (stdlib-only CLIP BPE tokenizer for ASCII class
    names) and the local `mobileclip2_b.ts` (the text encoder YOLOE-26 was trained with,
    `text_model: mobileclip2:b`) produce text features, the model's own text head turns them into
    class embeddings and `set_classes` installs them. The embeddings are cached per model + list and
    the 250 MB encoder is freed right after encoding. No `clip`/`ftfy` package is installed.
  - **By example**: `YOLOEVPSegPredictor` encodes the named boxes once. Matches are strongest on
    the same scene; an object photographed elsewhere usually scores lower.
- Runs on `cuda:0` when available; a CPU fallback is shown in the UI.

## API (127.0.0.1 only; foreign `Host`/`Origin` are refused)

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/` | UI |
| `GET` | `/api/status` | Active tab, asset checks, offline flags, Tab 1 and Tab 2 live state |
| `POST` | `/api/tab` | `{"tab": "vision" \| "gestures"}`: exclusive switch |
| `GET` | `/stream/robot` | Re-served ESP32-CAM MJPEG (Tab 1 only; the server is the single stream consumer) |
| `GET` | `/api/vision/snapshot` | A live frame (newest stream frame, else `/capture`) |
| `POST` | `/api/vision/camera` | `{"base_url"}`: change the ESP32-CAM URL |
| `POST` | `/api/vision/target` | By name: `{"mode": "text", "classes": ["cup", "keys", ...], "model", "conf"}` (or `"classes": "cup, keys"`; up to 150 names of letters, digits, spaces, `-`, `'`). By example: `{"image_base64", "boxes": [{"roi": [x, y, w, h], "label"}, ...], "model", "conf"}`; equal labels (any case) share one class; a single `"roi"` + `"label"` is still accepted. |
| `POST` | `/api/vision/target/clear` | Stop detecting (until classes are set again) |
| `POST` | `/api/vision/settings` | `{"conf"}`: live confidence threshold |
| `GET` | `/stream/webcam` | Mirrored webcam preview (Tab 2 only) |
| `GET` | `/api/gestures/events` | SSE stream of signal changes (`event: signal`) |
| `POST` | `/api/gestures/events/clear` | Clear the event log |
| `POST` | `/api/car/command` | `{"direction": "forward"\|"backward"\|"left"\|"right"\|"stop"}` (`W`/`S`/`A`/`D`/`X`; drive requires Tab 1 + active BLE) |
| `POST` | `/api/car/stop` | Unconditional stop (`X`), compatible with `navigator.sendBeacon` |
| `POST` | `/api/car/connect` | Trigger HC-05 BLE connect (`409` if `--no-car`) |
| `POST` | `/api/car/disconnect` | Send `X` and disconnect HC-05 BLE |

## Files

- `server.py`: HTTP server, exclusive tab lifecycle, console banner.
- `car_link.py`: thread-safe HC-05 BLE GATT `FFE0/FFE1` car link (`W/S/A/D/X`) and advisory `HC-SR04` parser (`D:<mm>mm`, `D:ERR(...)`).
- `../p/p.ino`: Arduino Uno L298N + HC-05 + HC-SR04 sketch (`W/S/A/D/X`, manual upload via Arduino IDE).
- `camera_stream.py`: single-consumer ESP32-CAM MJPEG reader. It handles `Content-Length`,
  boundary-scanned and chunked parts, keeps only the newest frame and reconnects with bounded backoff.
- `lan.py`: LAN-only URL validation; the host is pinned to the resolved private IP.
- `vision_runner.py`: YOLOE engine (class names or named boxes), the default class list and the
  Tab 1 inference loop.
- `clip_tokenizer.py`: stdlib-only CLIP BPE tokenizer for class names (pinned local vocabulary).
- `gesture_signals.py`: Tab 2 capture and recognition threads that emit direct signals.
- `local_assets.py`: pinned asset manifest, SHA-256 checks, offline environment and network guard.
- `tests/`: hardware-free tests with in-test fakes (no camera, webcam, GPU or model files).

## Verification status

The automated tests use fakes and prove nothing about devices. Live hardware runs (the real
OV2640 ESP32-CAM for Tab 1, the real laptop webcam for Tab 2, and switching between them) are
recorded on the pull request.
