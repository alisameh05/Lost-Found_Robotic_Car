# Offline YOLOE on Windows

`local-yoloe-v1` runs the local visual matcher with recorded robot video and simulated operator input, command output and proximity. Profiles are selected at process startup. Leave `LAF_SIMULATION_PROFILE` unset for records only. The explicit `fixture-v1` and `fixture-review-v1` profiles run without model dependencies.

## Set up and start

Use the isolated Phase 04 Python 3.11.14 environment and review the [vision dependency and asset notices](../experiments/vision/NOTICES.md). The one-time online setup downloads the hash-pinned CUDA wheels and assets. Install the backend lock into the same environment with `install` so the vision packages remain installed. The two locks agree on overlapping pins.

```powershell
./experiments/vision/setup.ps1
$visionPython = '.local-runtime/venv/Scripts/python.exe'
uv pip install --python $visionPython --require-hashes --only-binary :all: -r backend/requirements.lock --cache-dir .local-runtime/uv-cache
& $visionPython -m pip check
```

After this setup the same commands can use `setup.ps1 -Offline` and `uv pip install --offline` with the populated caches. Both application environments use project-local Python. Start the [records-mode frontend](README.md) and the backend from the repository root.

```powershell
$env:LAF_SIMULATION_PROFILE = 'local-yoloe-v1'
$env:LAF_YOLOE_ASSETS = (Resolve-Path '.local-runtime/assets').Path
& $visionPython -m backend.app
```

The default footage is the included robot JPEG. To use a different recorded scene, set `LAF_RECORDED_ROBOT_JPEG` to its local path before launch. The backend validates a single RGB JPEG with a maximum of 640 × 480 pixels and a 128 KiB total frame envelope. The simulation repeatedly samples the recording with new acquisition IDs. Open an eligible saved Lost target, select the simulated input mode, acquire control, and start when the matching service reports Ready.

## Matching profile v1

| Setting | Value |
| --- | --- |
| Checkpoint | `yoloe-26s-seg.pt`, Ultralytics assets release v8.4.0, 31,072,171 bytes |
| Checkpoint SHA-256 | `48f24206bc8680d60cbbfa296b0140da849669b9515058b72f5a945142df0654` |
| Device and packages | NVIDIA CUDA device 0, PyTorch 2.6.0+cu124, torchvision 0.21.0+cu124, Ultralytics 8.4.23, NumPy 1.26.4, OpenCV 4.11.0.86 with contrib installed last, Pillow 12.1.1 |
| Predictor | YOLOEVPSegPredictor, one visual class, FP32, inference size 640, confidence 0.25 |
| Candidate selection | Highest-confidence valid box. Ties use ascending original-frame left, top, right, then bottom. Clip to the frame and round outward for the stored overlay. |
| Supervision | 90 s startup deadline, 2.5 s without fresh progress, 250 ms idle probe interval, 2 s restart delay. Frames older than the fixture profile's 750 ms acquisition-age limit cannot refresh readiness or produce evidence. |

The worker checks the local checkpoint and package versions, initializes CUDA, and runs a visual-prompt warmup before reporting Ready. It disables Ultralytics automatic installs and online mode and denies DNS and socket connections inside the worker. It stores library settings under the backend's local data root. The selected model uses the [Ultralytics AGPL-3.0 license](../experiments/vision/notices/Ultralytics-AGPL-3.0.txt). The model and sample assets are installed explicitly. The hash inventory and upstream terms are in the [Phase 04 asset manifest](../experiments/vision/assets.json) and [notices](../experiments/vision/NOTICES.md).

The backend resolves the saved object's checksum-validated normalized reference and ROI once per session and worker. The worker uses source-pixel corners against that image, encodes the first prompt against a separate robot frame, and reuses the embedding for subsequent frames. A new session, worker or configured checkpoint requires a new prompt. Control generation changes require new eligible frames and give no authority to earlier replies. Captured evidence is the full decoded JPEG saved as a lossless PNG with an independent box.

## Rejection continuity profile v1 (T5)

Continuity starts when Reject commits. The backend retains the JPEG and source-pixel box from the exact reviewed frame for this search. A CPU task compares that template against the latest accepted robot frame. The same task can run while Paused, when the YOLOE worker only receives health probes. Tracking has no authority to write evidence, grant movement or perform session actions.

| Setting | Initial policy and rationale |
| --- | --- |
| Work and cadence | One frame in flight, one replaceable latest frame, and at most four border background samples. The simulated source polls at the tighter of 100 ms or half the input deadline (90 ms with the current profile). A result must still be for the latest frame and within the 750 ms acquisition-age bound. A crossing requires consecutive acquisition numbers and increasing source times separated by at most 180 ms. The sequence check excludes missing acquisitions even when their combined time fits this window. |
| Association | Search translations in a grayscale image downscaled to at most 160 × 120. Sample a 10 × 10 grid from the exact reviewed box. Require a box of at least 10 × 10 in working pixels, 20 visible sample points and visible template standard deviation of at least 20 intensity levels. Require a mean absolute error of at most 15 and no competing location within 5 intensity levels of the best match. Exclude the local peak within a quarter of the template size on each axis from that comparison. Reject the association if 20 uncovered points at the last trusted location still show plausible texture under an illumination change (correlation of at least 0.93 and observed standard deviation of at least 8 levels). |
| Local motion and uncertainty | Limit each associated translation to half the template width and height per acquisition. Start or reacquire within the same distance of the reviewed box or the last confidently associated full box. A score between the match cutoff and 26, insufficient texture, a competing location, or a corner crossing interrupts the witness. A finite best error of 26 or higher can corroborate an already observed border passage. A missing match by itself never proves exit. |
| Exit | Observe a full, uniquely associated box, then outward motion across one edge with more than half of the box initially visible and finally at most 30% visible. On the next acquisition, the former footprint must match the clear border seen earlier in the same trajectory. The mean border difference must be at most 8 intensity levels and at most 15% of pixels may differ by more than 24 levels. The clear border check rejects a new occluder in that footprint. |
| Re-entry | After exit, observe the same uniquely associated box enter through the same edge within half a template width and height of the last visible exit position. It must start at most 30% visible, then move inward until it is fully in view. The preceding frame must show more than half of the box. A full box that appears in the interior after a disappearance gives no re-entry evidence. The ordinary candidate gates still apply. |
| Recovery | Gaps clear partial crossings. A witnessed exit can precede a new complete return after a gap in the same stream and generation. Ambiguity, source loss, a source/clock epoch change, worker replacement or control generation change clears the trajectory and any witnessed exit. The rejected template and suppression remain until a verified exit and return, session end, or backend restart. A completed return can be observed while Paused. Resume requires the usual readiness, recovery and fresh-input checks. |

The initial settings were exercised with 480 × 262 synthetic RGB JPEG frames on the existing simulated acquisition path. The textured 96 × 72 region moved from fully inside the frame to 75%, 50%, and 25% visible before the clear border frame. The reversed path established re-entry. The replay also substitutes nearby similar or repeated patterns, low contrast, a changed border, a duplicate/gap and new source/worker epochs. The trajectory and appearance checks keep suppression through those interruptions. This translation-based policy can remain suppressed with small targets, camera motion, changing scale, poor texture or an uncertain border. These runs support the initial thresholds for replay. Physical robot video and formal recognition trials remain future qualification work.

## Internal worker IPC v1

The Windows spawned child receives a private, bounded pipe. The parent sends at most one request at a time and keeps only the latest waiting robot frame. Pipe I/O runs outside the event loop. JSON headers use a 4 KiB limit and strict keys, types and version. `prepare` and `frame` carry a separate bounded binary message whose length and image size must agree with the validated header. A reference can use up to 100,000,000 encoded bytes and 20 million pixels. A robot image uses the simulation profile's frame bounds.

- Startup sends `ready` or `startup_failed`, tagged with the backend boot and worker instance.
- `prepare` supplies the session, immutable managed reference ID, format, dimensions, byte count and ROI. `clear` invalidates the prompt when the session ends.
- `frame` carries the prompt and session IDs, control generation, source stream and clock epochs, acquisition sequence, source timestamp, unique backend frame ID, dimensions and byte count.
- `probe` exercises CUDA when no eligible search work is active. Every solicited reply must echo the entire request identity and its single-use counter. A frame reply adds either one original-pixel box or null. Other replies use null.

The backend checks the echoed identity, live stream epoch, current session and control generation, and the conservative age from original acquisition. A malformed or replayed reply, hung call or dead child closes AI readiness and routes active recovery through `AIUnavailable`. The backend revokes logical permission before terminating or replacing the child. The child watches the backend owner's process handle so an owner exit shuts down the child. A replacement can restore readiness. Acknowledgment, explicit Resume, neutral and a fresh hold are still required before logical movement.

## Reproduce acceptance checks

```powershell
$env:LAF_TEST_YOLOE_ASSETS = (Resolve-Path '.local-runtime/assets').Path
& $visionPython -m pytest backend/tests/test_vision_worker.py -q -s
& $visionPython -m pytest backend/tests/test_local_matching.py -q
& $visionPython -m pytest backend/tests/test_candidate_continuity.py backend/tests/test_candidate_review.py -q
& $visionPython -m pytest experiments/vision -q
```

For the browser journey, set `LAF_TEST_PYTHON` to the absolute path to the same interpreter. Build the frontend, then run `npm run test:e2e -- e2e/records.spec.ts -g 'offline assets|offline YOLOE' --workers=1` from `frontend`.

On the Windows RTX 4050 Laptop GPU (driver 560.94, 6,141 MiB dedicated VRAM), two spawned checks reached Ready in 9.8 and 43.1 s under different local loads. The off-center person ROI from `bus.jpg` found a candidate in `zidane.jpg` (640 × 360). Its original-pixel box was approximately `[374.41, 21.90, 574.93, 359.65]` in corner order. The first prompted exchanges took 172 and 1,084 ms. Five warmed exchanges per run took 19–79 ms across both runs. These timings include IPC and decode. The slower first result exceeded the 750 ms assembled-search frame cutoff, so the next fresh warmed frame was eligible. The hand-only distractor and flat negative returned no match. The synthetic wallet in the default full-frame scene was also missed at 0.25, so use the recorded person pair above to reproduce the connected browser match. The browser run confirmed the match, compared all evidence pixels with the recorded source, and reopened the saved outcome after a backend restart using the same temporary SQLite and media directories.

## Combined `ble_terminal` VGA & AI Overlay Bench Evidence (2026-12-06 — Ticket #141)

- **Live ESP32-CAM (`640x480` VGA, `192.168.1.152:81/stream`) + RTX 4050 `yoloe-26s-seg.pt` + DirectShow webcam (using loopback `StubTerminalTransport` only for unpowered HC-05 BLE `C6:1F:72:B5:76:EA`):**
  - Phase A (`10.01 s`, non-matching target): `7` YOLOE exchanges (`0.7 Hz`), `20.67 ms` min / `39.58 ms` median / `109.27 ms` max latency; live `ai_observation.state == "searching"` delivered on `/video/robot` alongside `5.5 fps` robot video (`239.63 ms` median SM-4, `920.03 ms` max tail) and `10.09 fps` webcam preview.
  - Phase B (`10.07 s`, live dark-scene crop ROI): `13` YOLOE exchanges (`1.29 Hz`), `19.85 ms` min / `28.21 ms` median / `99.48 ms` max latency; `candidate_sample: null` on the dark static desk scene (`8,182` bytes).
- **Recorded-Scene GPU Replay (`bus.jpg` -> `zidane.jpg` `640x360` over loopback HTTP/MJPEG `/clock` + real RTX 4050 + real DirectShow webcam, labeled separately from live camera):**
  - YOLOE exchanges: `21.94 ms` min / `39.86 ms` median / `149.40 ms` max (`6.48 Hz` including first-frame prompt encoding).
  - Observed live `ai_observation` transitions: `candidate` (`box={x:374, y:21, width:201, height:339}`, `confidence=0.4485`) triggering `candidate_pending` Match Review, followed after `Reject` + `Resume` by `suppressed` (`box={x:374, y:21, width:201, height:339}`, `confidence=0.4485`).
  - Standalone `20.74 fps` loopback VGA capacity run (without candidate pause) sustained `19.24 Hz` YOLOE exchanges (`17.16 Hz` distinct observations, `33.61 ms` median / `60.53 ms` p95 / `74.63 ms` max).
