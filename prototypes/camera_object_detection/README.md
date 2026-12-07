# PROTOTYPE — unqualified Fixture: ESP32-CAM detection + webcam gesture signals

> **PROTOTYPE — unqualified Fixture (no device or SM-2 qualification claimed).**
> A standalone bench tool on real hardware. It is not the product backend or frontend, it sends
> nothing over BLE or Serial, and it has no simulated camera, car or gesture mode.

A local two-tab server on `http://127.0.0.1:8765`. It runs **strictly offline** and loads only
the repository-provisioned model files.

| Tab | Hardware | What it does |
| --- | --- | --- |
| **1 · ESP32-CAM + YOLOE** | ESP32-CAM (OV2640) on the LAN: `:81/stream` MJPEG and `/capture` | Grab a live frame or upload a JPEG/PNG, then for each object type a **class name** and drag a tight box around it (up to 20 boxes, 10 classes; the same name on several boxes gives one class more examples). Choose `yoloe-26s-seg.pt` (default) or `yoloe-26n-seg.pt` and a confidence (default `0.25`), then **Set Classes**. Live detections are drawn over the stream in a per-class colour with the class name and confidence, plus camera FPS, inference FPS, latency and device. A hint shows each class's best score in the latest frame, also when it is below the threshold (for example `keys 0.18 below 0.25`). |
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
| `-NoBrowser` | Do not open the browser. |
| `-Test` | Run the hardware-free unit tests and `ruff check`, then exit. |
| `-DryRun` | Validate the runtime and model files and print the server command, without starting it. |

Stop with `Ctrl+C` or `SIGTERM`; the active camera and inference loop are stopped and released.
Do not run this at the same time as the real backend (both would open the same webcam).

## Strictly local models

| File | Bytes | SHA-256 |
| --- | --- | --- |
| `yoloe-26s-seg.pt` (default) | 31,072,171 | `48f24206bc8680d60cbbfa296b0140da849669b9515058b72f5a945142df0654` |
| `yoloe-26n-seg.pt` (optional) | 11,710,443 | `1741c1f8da3cea47e2c01829c334a50dc0b9bbd05e685b90a3ce84fae32c8c1b` |
| `hand_landmarker.task` | 7,819,105 | `fbc2a30080c3c557093b5ddfc334698132eb341044ccee322ccf8bcf3607cde1` |

- `run.ps1` and the server both check exact size and SHA-256 before anything is loaded. A model
  that fails is not selectable.
- `YOLO_OFFLINE=true` and `YOLO_AUTOINSTALL=false` are set before Ultralytics is imported.
- Model loading and inference run under a per-thread network-denial audit hook. A model that tries
  to connect is refused.
- Only YOLOE **visual prompting** (`YOLOEVPSegPredictor`) is used, so no CLIP text encoder is
  needed. The named boxes are encoded once and the cached embeddings are reused on every live
  frame. Runs on `cuda:0` when available; a CPU fallback is shown in the UI.
- These checkpoints have **no built-in vocabulary**: nothing is detected until classes are set.
  Matches are strongest on the same scene; an object photographed elsewhere usually scores lower
  (watch the best-score hint and lower the threshold, or grab the reference from the ESP32-CAM).

## API (127.0.0.1 only; foreign `Host`/`Origin` are refused)

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/` | UI |
| `GET` | `/api/status` | Active tab, asset checks, offline flags, Tab 1 and Tab 2 live state |
| `POST` | `/api/tab` | `{"tab": "vision" \| "gestures"}`: exclusive switch |
| `GET` | `/stream/robot` | Re-served ESP32-CAM MJPEG (Tab 1 only; the server is the single stream consumer) |
| `GET` | `/api/vision/snapshot` | A live frame (newest stream frame, else `/capture`) |
| `POST` | `/api/vision/camera` | `{"base_url"}`: change the ESP32-CAM URL |
| `POST` | `/api/vision/target` | `{"image_base64", "boxes": [{"roi": [x, y, w, h], "label"}, ...], "model", "conf"}`; equal labels (any case) share one class. The older single `"roi"` + `"label"` body is still accepted. |
| `POST` | `/api/vision/target/clear` | Clear the classes |
| `POST` | `/api/vision/settings` | `{"conf"}`: live confidence threshold |
| `GET` | `/stream/webcam` | Mirrored webcam preview (Tab 2 only) |
| `GET` | `/api/gestures/events` | SSE stream of signal changes (`event: signal`) |
| `POST` | `/api/gestures/events/clear` | Clear the event log |

## Files

- `server.py`: HTTP server, exclusive tab lifecycle, console banner.
- `camera_stream.py`: single-consumer ESP32-CAM MJPEG reader. It handles `Content-Length`,
  boundary-scanned and chunked parts, keeps only the newest frame and reconnects with bounded backoff.
- `lan.py`: LAN-only URL validation; the host is pinned to the resolved private IP.
- `vision_runner.py`: YOLOE visual-prompt engine and the Tab 1 inference loop.
- `gesture_signals.py`: Tab 2 capture and recognition threads that emit direct signals.
- `local_assets.py`: pinned asset manifest, SHA-256 checks, offline environment and network guard.
- `tests/`: hardware-free tests with in-test fakes (no camera, webcam, GPU or model files).

## Verification status

The automated tests use fakes and prove nothing about devices. Live hardware runs (the real
OV2640 ESP32-CAM for Tab 1, the real laptop webcam for Tab 2, and switching between them) are
recorded on the pull request.
