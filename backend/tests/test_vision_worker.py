import asyncio
import base64
import json
import os
import time
from io import BytesIO
from pathlib import Path
from threading import Event

import pytest
from PIL import Image, ImageOps

from backend.app.vision_model import select_box
from backend.app.vision_worker import (
    FrameLimits,
    LocalPipe,
    Prompt,
    VisionProcess,
    WorkerFault,
    launch_process,
    receive,
    send,
)

LIMITS = FrameLimits(131072, 640, 480, 307200)


def test_stalled_os_launch_reports_deadline_and_reaps_late_worker() -> None:
    release, closed = Event(), Event()

    class DelayedLaunch:
        def start(self):
            assert release.wait(3)

        def close(self):
            closed.set()
            return True

    async def exercise():
        overdue = asyncio.Event()
        launch = asyncio.create_task(launch_process(DelayedLaunch, 0.05, overdue.set))
        await asyncio.wait_for(overdue.wait(), timeout=2)
        assert not launch.done()
        launch.cancel()
        with pytest.raises(asyncio.CancelledError):
            await launch
        release.set()
        assert await asyncio.to_thread(closed.wait, 2)

    asyncio.run(exercise())


def test_original_pixel_box_selection_clips_edges_and_orders_ties() -> None:
    rows = [
        [float("nan"), 0, 80, 40, 0.99, 0],
        [130, 0, 160, 30, 0.92, 0],
        [3, 10, 80, 5, 0.9, 0],
        [2, 2, 25, 100, 0.81, 0],
        [-0.25, 2.5, 150, 80, 0.81, 0],
        [1, 1, 30, 30, 0.99, 1],
    ]
    assert select_box(rows, 120, 70) == ((0.0, 2.5, 120.0, 70.0), 0.81)


def replay_worker(
    pipe: LocalPipe, boot: str, worker: str, assets: Path | None, settings: Path, limits: FrameLimits,
) -> None:
    with pipe:
        send(pipe, {"kind": "ready", "boot": boot, "worker": worker})
        request = receive(pipe)
        response = {**request, "box": None, "confidence": None}
        send(pipe, response)
        receive(pipe)
        send(pipe, response)


def test_worker_cannot_refresh_progress_with_a_replayed_reply(tmp_path: Path) -> None:
    with VisionProcess("test-boot", None, tmp_path, LIMITS, target=replay_worker) as worker:
        worker.initialize()
        assert worker.exchange("probe") is None
        with pytest.raises(WorkerFault, match="identity"):
            worker.exchange("probe")


def worker_waiting_for_shutdown(
    pipe: LocalPipe, boot: str, worker: str, assets: Path | None, settings: Path, limits: FrameLimits,
) -> None:
    with pipe:
        send(pipe, {"kind": "ready", "boot": boot, "worker": worker})
        try:
            pipe.recv_bytes()
        except EOFError:
            (settings / "released").touch()


def test_idle_worker_can_release_its_runtime_before_exit(tmp_path: Path) -> None:
    with VisionProcess("test-boot", None, tmp_path, LIMITS, target=worker_waiting_for_shutdown) as worker:
        worker.initialize()
    assert (tmp_path / "released").is_file()
    assert worker.exitcode == 0
    assert worker.close()


@pytest.mark.parametrize("bad_asset", ["missing", "changed"])
def test_invalid_local_assets_fail_before_native_start(tmp_path: Path, bad_asset: str) -> None:
    if os.name != "nt":
        pytest.skip("The pinned CUDA profile requires Windows")
    if bad_asset == "changed":
        (tmp_path / "yoloe-26s-seg.pt").write_bytes(b"not the approved checkpoint")
    with VisionProcess("test-boot", tmp_path, tmp_path / "config", LIMITS) as worker:
        with pytest.raises(WorkerFault) as failure:
            worker.initialize()
        assert failure.value.cause == "MEDIA_UNAVAILABLE"


def jpeg_frame(path: Path, limit: tuple[int, int]) -> tuple[bytes, int, int]:
    output = BytesIO()
    with Image.open(path) as original, ImageOps.exif_transpose(original) as image:
        image.thumbnail(limit)
        image.convert("RGB").save(output, "JPEG", quality=88)
        return output.getvalue(), image.width, image.height


def test_pinned_windows_gpu_worker(tmp_path: Path) -> None:
    selection = os.environ.get("LAF_TEST_YOLOE_ASSETS")
    if not selection:
        pytest.skip("Set LAF_TEST_YOLOE_ASSETS to run the real offline Windows CUDA worker")
    assets = Path(selection).resolve()
    reference, width, height = jpeg_frame(assets / "bus.jpg", (900, 1100))
    prompt = Prompt("saved-reference", "image/jpeg", width, height, (50, 390, 190, 510), reference)
    positive = jpeg_frame(assets / "zidane.jpg", (640, 480))
    hands = jpeg_frame(assets / "right_hands.jpg", (640, 480))
    neutral = BytesIO()
    Image.new("RGB", (320, 192), "#888888").save(neutral, "JPEG")
    negative = neutral.getvalue(), 320, 192
    start = time.perf_counter()
    with VisionProcess("test-boot", assets, tmp_path / "config", LIMITS) as worker:
        worker.initialize()
        startup_ms = (time.perf_counter() - start) * 1000
        worker.exchange("prepare", prompt.fields("test-session"), reference)
        for sequence, (image, w, h) in enumerate([positive] * 6 + [hands, negative], 1):
            fields = {"session": "test-session", "generation": 1, "prompt": prompt.id,
                      "frame": f"frame-{sequence}", "stream": "stream-1", "clock": "clock-1",
                      "sequence": sequence, "source_us": sequence,
                      "width": w, "height": h, "size": len(image)}
            started = time.perf_counter()
            result = worker.exchange("frame", fields, image)
            elapsed_ms = (time.perf_counter() - started) * 1000
            print(f"frame={sequence} box={result} worker_roundtrip_ms={elapsed_ms:.2f}")
            if sequence <= 6:
                assert result is not None
                box, confidence = result
                assert 0 <= box[0] < box[2] <= w and 0 <= box[1] < box[3] <= h
                assert 0.0 <= confidence <= 1.0
            else:
                assert result is None
        first_fields = fields
        library = Path(__file__).resolve().parents[2] / "frontend/src/lib/fixtures/reference-images.json"
        wallet = json.loads(library.read_text(encoding="utf-8"))["sample-wallet-reference"]
        wallet_bytes = base64.b64decode(wallet["base64"])
        prompt = Prompt("wallet-reference", "image/jpeg", wallet["width"], wallet["height"],
                        (148, 87, 342, 186), wallet_bytes)
        worker.exchange("clear")
        worker.exchange("prepare", prompt.fields("wallet-session"), wallet_bytes)
        robot = Path(__file__).resolve().parents[1] / "app/preview_fixture/robot.jpg"
        image, w, h = jpeg_frame(robot, (640, 480))
        fields = {
            **first_fields, "session": "wallet-session", "prompt": prompt.id, "frame": "wallet-1",
            "sequence": 9, "source_us": 9, "width": w, "height": h, "size": len(image),
        }
        print(f"wallet_box={worker.exchange('frame', fields, image)}")
    assert worker.exitcode == 0
    print(f"worker_startup_ms={startup_ms:.2f} worker_exitcode={worker.exitcode}")


def test_ipc_v2_returns_box_and_confidence_and_rejects_invalid_confidence(tmp_path: Path) -> None:
    from backend.app.vision_worker import VERSION
    from backend.tests.vision_stub import controlled_worker, publish

    assert VERSION == 2
    settings = tmp_path / "vision"
    with VisionProcess("test-boot", None, settings, LIMITS, target=controlled_worker) as worker:
        worker.initialize()
        assert worker.exchange("probe") is None
        fields = {
            "session": "s1", "generation": 1, "prompt": "p1", "frame": "f1",
            "stream": "stream-1", "clock": "clock-1", "sequence": 1, "source_us": 100,
            "width": 64, "height": 48, "size": 3,
        }
        assert worker.exchange("frame", fields, b"abc") is None
        publish(settings / "candidate.json", json.dumps({"box": [2.0, 4.0, 20.0, 30.0], "confidence": 0.75}))
        assert worker.exchange("frame", {**fields, "frame": "f2", "sequence": 2, "source_us": 200}, b"abc") == (
            (2.0, 4.0, 20.0, 30.0), 0.75,
        )


def patched_worker(
    pipe: LocalPipe, boot: str, worker: str, assets: Path | None, settings: Path, limits: FrameLimits,
) -> None:
    patch = json.loads((settings / "patch.json").read_text(encoding="utf-8"))
    with pipe:
        send(pipe, {"kind": "ready", "boot": boot, "worker": worker})
        request = receive(pipe)
        if "size" in request:
            pipe.recv_bytes(int(request["size"]))
        response: dict[str, object] = {**request, "box": None, "confidence": None, **patch}
        if patch.get("confidence") == "omit":
            response.pop("confidence")
        send(pipe, response)


@pytest.mark.parametrize("reply_patch", [
    {"confidence": "omit"},
    {"box": [2.0, 4.0, 10.0, 12.0], "confidence": None},
    {"box": None, "confidence": 0.5},
    {"box": [2.0, 4.0, 10.0, 12.0], "confidence": 1.2},
    {"box": [2.0, 4.0, 10.0, 12.0], "confidence": -0.01},
    {"box": [2.0, 4.0, 10.0, 12.0], "confidence": True},
])
def test_ipc_v2_rejects_malformed_confidence_replies(tmp_path: Path, reply_patch: dict[str, object]) -> None:
    tmp_path.mkdir(exist_ok=True)
    (tmp_path / "patch.json").write_text(json.dumps(reply_patch), encoding="utf-8")
    with VisionProcess("test-boot", None, tmp_path, LIMITS, target=patched_worker) as worker:
        worker.initialize()
        fields = {
            "session": "s1", "generation": 1, "prompt": "p1", "frame": "f1",
            "stream": "stream-1", "clock": "clock-1", "sequence": 1, "source_us": 100,
            "width": 64, "height": 48, "size": 3,
        }
        with pytest.raises(WorkerFault) as exc:
            worker.exchange("frame", fields, b"abc")
        assert exc.value.cause == "PROTOCOL_UNSUPPORTED"


def test_ipc_v2_rejects_non_null_confidence_on_probe(tmp_path: Path) -> None:
    tmp_path.mkdir(exist_ok=True)
    (tmp_path / "patch.json").write_text(json.dumps({"box": None, "confidence": 0.5}), encoding="utf-8")
    with VisionProcess("test-boot", None, tmp_path, LIMITS, target=patched_worker) as worker:
        worker.initialize()
        with pytest.raises(WorkerFault) as exc:
            worker.exchange("probe")
        assert exc.value.cause == "PROTOCOL_UNSUPPORTED"
