import hashlib
import io
import os
import socket
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pytest
from clip_tokenizer import ClipTokenizer
from local_assets import (
    ASSETS,
    GUARD,
    AssetError,
    check_assets,
    enforce_offline_env,
    verify_asset,
)
from PIL import Image
from vision_runner import (
    DEFAULT_CLASSES,
    PromptSpec,
    VisionRunner,
    YoloeEngine,
    build_prompt,
    build_text_prompt,
    clamp_conf,
    decode_image,
    filter_rows,
    normalize_class_name,
    roi_to_xyxy,
)

# --- local assets ---------------------------------------------------------------------------


def test_pinned_manifest_matches_the_issue_and_assets_json():
    assert ASSETS["yoloe-26s-seg.pt"] == (31_072_171, "48f24206bc8680d60cbbfa296b0140da849669b9515058b72f5a945142df0654")
    assert ASSETS["yoloe-26n-seg.pt"] == (11_710_443, "1741c1f8da3cea47e2c01829c334a50dc0b9bbd05e685b90a3ce84fae32c8c1b")
    assert ASSETS["hand_landmarker.task"] == (7_819_105, "fbc2a30080c3c557093b5ddfc334698132eb341044ccee322ccf8bcf3607cde1")
    assert ASSETS["mobileclip2_b.ts"] == (253_794_476, "35d7f213e4d75f38514e4656ad3cb91158bd33e3805d8ac349f23b186f66982f")
    assert ASSETS["bpe_simple_vocab_16e6.txt.gz"] == (1_356_917, "924691ac288e54409236115652ad4aa250f48203de50a9e4722a6ecd48d6804a")


def test_verify_asset_checks_exact_size_and_sha256(tmp_path):
    data = b"local model bytes"
    (tmp_path / "m.pt").write_bytes(data)
    good = {"m.pt": (len(data), hashlib.sha256(data).hexdigest())}
    assert verify_asset(tmp_path, "m.pt", good) == tmp_path / "m.pt"
    with pytest.raises(AssetError, match="bytes"):
        verify_asset(tmp_path, "m.pt", {"m.pt": (len(data) + 1, hashlib.sha256(data).hexdigest())})
    with pytest.raises(AssetError, match="SHA-256"):
        verify_asset(tmp_path, "m.pt", {"m.pt": (len(data), "0" * 64)})
    with pytest.raises(AssetError, match="cannot read"):
        verify_asset(tmp_path, "missing.pt", {"missing.pt": (1, "0" * 64)})
    with pytest.raises(AssetError, match="not a pinned"):
        verify_asset(tmp_path, "other.pt", good)


def test_check_assets_reports_each_file(tmp_path):
    report = check_assets(tmp_path)
    assert set(report) == set(ASSETS)
    assert not any(status.ok for status in report.values())


def test_offline_env_is_enforced(monkeypatch, tmp_path):
    monkeypatch.setenv("YOLO_OFFLINE", "false")
    monkeypatch.setenv("YOLO_AUTOINSTALL", "true")
    monkeypatch.delenv("YOLO_CONFIG_DIR", raising=False)
    enforce_offline_env(tmp_path)
    assert os.environ["YOLO_OFFLINE"] == "true"
    assert os.environ["YOLO_AUTOINSTALL"] == "false"
    assert os.environ["YOLO_CONFIG_DIR"] == str(tmp_path)


def test_network_guard_denies_only_the_guarded_thread():
    before = GUARD.attempt_count
    with GUARD.deny(), pytest.raises(RuntimeError, match="Network access denied"):
        socket.getaddrinfo("localhost", 80)
    assert GUARD.attempt_count == before + 1

    errors = []

    def other_thread():
        try:
            socket.getaddrinfo("localhost", 80)
        except RuntimeError as exc:  # pragma: no cover - would be a guard leak
            errors.append(exc)

    with GUARD.deny():
        t = threading.Thread(target=other_thread)
        t.start()
        t.join()
    assert errors == []
    socket.getaddrinfo("localhost", 80)  # outside deny(): allowed again


# --- helpers ---------------------------------------------------------------------------------


def jpeg_bytes(w=64, h=48, fmt="JPEG"):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (10, 200, 30)).save(buf, fmt)
    return buf.getvalue()


def test_decode_image_and_roi_helpers():
    bgr, w, h = decode_image(jpeg_bytes(64, 48))
    assert (w, h) == (64, 48) and bgr.shape == (48, 64, 3)
    assert decode_image(jpeg_bytes(10, 8, "PNG"))[1:] == (10, 8)
    with pytest.raises(OSError):  # PIL.UnidentifiedImageError
        decode_image(b"not an image")
    assert roi_to_xyxy([10, 10, 20, 20], 64, 48) == (10.0, 10.0, 30.0, 30.0)
    assert roi_to_xyxy([-5, -5, 500, 500], 64, 48) == (0.0, 0.0, 64.0, 48.0)
    with pytest.raises(ValueError):
        roi_to_xyxy([0, 0, 1, 1], 64, 48)
    with pytest.raises(ValueError):
        roi_to_xyxy([0, 0, 10], 64, 48)
    assert clamp_conf(2) == 0.95 and clamp_conf(0) == 0.05 and clamp_conf("0.4") == 0.4
    with pytest.raises(ValueError):
        clamp_conf("nan")


def test_filter_rows_applies_threshold_class_and_bounds():
    rows = [
        [1, 2, 30, 40, 0.9, 0],
        [0, 0, 10, 10, 0.2, 0],     # below threshold
        [0, 0, 10, 10, 0.95, 1],    # another class
        [-5, -5, 500, 500, 0.5, 0], # clamped
        [5, 5, 5, 9, 0.8, 0],       # empty box
    ]
    out, best = filter_rows(rows, 64, 48, 0.25, ("keys",))
    assert [d["score"] for d in out] == [0.9, 0.5]
    assert out[1] == {"x1": 0.0, "y1": 0.0, "x2": 64.0, "y2": 48.0, "score": 0.5, "label": "keys", "class_id": 0}
    assert best == {"keys": 0.9}  # class 1 is outside the prompt and ignored


def test_filter_rows_names_each_class_and_reports_best_scores_below_the_threshold():
    rows = [
        [1, 1, 20, 20, 0.7, 1],
        [2, 2, 30, 30, 0.18, 0],      # weak "keys": hidden but reported as the best score
        [3, 3, 9, 9, 0.12, 0],
        [0, 0, 5, 5, float("nan"), 1],  # non-finite: skipped
        [0, 0, 5, 5, 0.99, 7],        # unknown class id: skipped
    ]
    out, best = filter_rows(rows, 64, 48, 0.25, ("keys", "phone"))
    assert [(d["label"], d["class_id"], d["score"]) for d in out] == [("phone", 1, 0.7)]
    assert best == {"keys": 0.18, "phone": 0.7}


def test_build_prompt_merges_class_names_and_validates_boxes():
    ref = np.zeros((48, 64, 3), dtype=np.uint8)
    p = build_prompt(ref, 64, 48, [([1, 1, 10, 10], "Keys"), ([20, 5, 10, 10], " phone  case "),
                                   ([30, 30, 8, 8], "keys")], "yoloe-26s-seg.pt")
    assert p.class_names == ("Keys", "phone case") and p.class_ids == (0, 1, 0)
    assert p.boxes[1] == (20.0, 5.0, 30.0, 15.0) and p.ref_size == (64, 48)
    assert p.label == "Keys, phone case"
    with pytest.raises(ValueError, match="at least one"):
        build_prompt(ref, 64, 48, [], "yoloe-26s-seg.pt")
    with pytest.raises(ValueError, match="class name"):
        build_prompt(ref, 64, 48, [([1, 1, 10, 10], "   ")], "yoloe-26s-seg.pt")
    with pytest.raises(ValueError, match=r"\[x, y, w, h\]"):
        build_prompt(ref, 64, 48, [("1,1,10,10", "keys")], "yoloe-26s-seg.pt")
    with pytest.raises(ValueError, match="at most 20 boxes"):
        build_prompt(ref, 64, 48, [([1, 1, 10, 10], "a")] * 21, "yoloe-26s-seg.pt")
    with pytest.raises(ValueError, match="at most 10 different"):
        build_prompt(ref, 64, 48, [([1, 1, 10, 10], f"c{i}") for i in range(11)], "yoloe-26s-seg.pt")
    assert normalize_class_name("x" * 60) == "x" * 40


# --- YoloeEngine with a fake local model ---------------------------------------------------


class FakeTensor:
    def __init__(self, rows):
        self._rows = rows

    def cpu(self):
        return self

    def tolist(self):
        return self._rows


@dataclass
class FakeResult:
    boxes: object


class FakeModel:
    def __init__(self, rows):
        self.calls = []
        self.rows = rows

    def set_classes(self, names, embeddings):
        self.classes = (list(names), embeddings)

    def predict(self, **options):
        self.calls.append(options)
        return [FakeResult(type("B", (), {"data": FakeTensor(self.rows)})())]


class FakeVP:
    pass


def make_engine(tmp_path, rows=None, network=False):
    loaded = []
    verified = []

    def load(path, device):
        if network:
            socket.getaddrinfo("example.com", 443)  # a download attempt must be refused
        model = FakeModel(rows or [[1, 1, 20, 20, 0.8, 0], [2, 2, 9, 9, 0.3, 0]])
        loaded.append((path, device, model))
        return model

    def verify(assets, name):
        verified.append(name)
        return assets / name

    engine = YoloeEngine(tmp_path, load_model=load, vp_predictor=FakeVP, device="cpu", verify=verify)
    return engine, loaded, verified


def spec(model="yoloe-26s-seg.pt"):
    ref = np.zeros((48, 64, 3), dtype=np.uint8)
    return PromptSpec(ref, ((8.0, 8.0, 40.0, 40.0),), (0,), ("keys",), model, (64, 48))


def test_engine_encodes_several_named_classes_and_labels_detections(tmp_path):
    rows = [[1, 1, 20, 20, 0.8, 1], [2, 2, 30, 30, 0.2, 0], [3, 3, 9, 9, 0.6, 2]]
    engine, loaded, _ = make_engine(tmp_path, rows=rows)
    ref = np.zeros((48, 64, 3), dtype=np.uint8)
    p = build_prompt(ref, 64, 48, [([1, 1, 10, 10], "keys"), ([20, 5, 10, 10], "phone"),
                                   ([30, 30, 8, 8], "Keys"), ([40, 2, 10, 10], "bottle")], "yoloe-26s-seg.pt")
    result = engine.set_prompt(p)
    vp = loaded[0][2].calls[0]["visual_prompts"]
    assert vp["cls"].tolist() == [0, 1, 0, 2] and len(vp["bboxes"]) == 4
    assert result["classes"] == ["keys", "phone", "bottle"] and result["boxes"] == 4
    out = engine.detect(np.zeros((48, 64, 3), np.uint8), 64, 48, 0.25)
    assert [(d["label"], d["class_id"]) for d in out["detections"]] == [("phone", 1), ("bottle", 2)]
    assert out["best"] == {"keys": 0.2, "phone": 0.8, "bottle": 0.6}
    target = engine.status()["target"]
    assert target["classes"] == ["keys", "phone", "bottle"]
    assert [b["label"] for b in target["boxes"]] == ["keys", "phone", "keys", "bottle"]


def test_engine_reports_unseen_classes_with_a_zero_best_score(tmp_path):
    engine, _, _ = make_engine(tmp_path, rows=[[1, 1, 20, 20, 0.1, 0]])
    engine.set_prompt(build_prompt(np.zeros((48, 64, 3), np.uint8), 64, 48,
                                   [([1, 1, 10, 10], "keys"), ([20, 5, 10, 10], "phone")], "yoloe-26n-seg.pt"))
    out = engine.detect(np.zeros((48, 64, 3), np.uint8), 64, 48, 0.25)
    assert out["detections"] == [] and out["best"] == {"keys": 0.1, "phone": 0.0}
    assert all(call.get("conf") == 0.05 for call in engine._model.calls)  # predicts at the floor


def test_engine_verifies_then_encodes_the_visual_prompt_once(tmp_path):
    engine, loaded, verified = make_engine(tmp_path)
    result = engine.set_prompt(spec())
    assert verified == ["yoloe-26s-seg.pt"]
    path, device, model = loaded[0]
    assert path == tmp_path / "yoloe-26s-seg.pt" and device == "cpu"
    first = model.calls[0]
    assert first["predictor"] is FakeVP and first["refer_image"] is not None
    assert first["visual_prompts"]["bboxes"].tolist() == [[8.0, 8.0, 40.0, 40.0]]
    assert first["visual_prompts"]["cls"].tolist() == [0]
    assert result["model"] == "yoloe-26s-seg.pt" and result["label"] == "keys"

    frame = np.zeros((48, 64, 3), dtype=np.uint8)
    out = engine.detect(frame, 64, 48, 0.5)
    out2 = engine.detect(frame, 64, 48, 0.25)
    for call in model.calls[1:]:
        assert "refer_image" not in call and "visual_prompts" not in call  # cached embedding reused
    assert [d["score"] for d in out["detections"]] == [0.8]
    assert [d["score"] for d in out2["detections"]] == [0.8, 0.3]
    assert out["width"] == 64 and out["latency_ms"] >= 0


def test_engine_switches_to_the_nano_model_and_rejects_unknown_models(tmp_path):
    engine, loaded, verified = make_engine(tmp_path)
    engine.set_prompt(spec("yoloe-26n-seg.pt"))
    assert verified == ["yoloe-26n-seg.pt"]
    with pytest.raises(ValueError):
        engine.set_prompt(spec("yolov8x-worldv2.pt"))


def test_engine_refuses_a_model_that_tries_the_network(tmp_path):
    engine, _, _ = make_engine(tmp_path, network=True)
    with pytest.raises(RuntimeError, match="Network access denied"):
        engine.set_prompt(spec())
    assert not engine.loaded


def test_engine_rejects_an_asset_that_fails_validation(tmp_path):
    engine = YoloeEngine(tmp_path, load_model=lambda p, d: pytest.fail("must not load"), vp_predictor=FakeVP,
                         device="cpu")
    with pytest.raises(AssetError):
        engine.set_prompt(spec())


def test_release_keeps_the_prompt_and_clear_drops_it(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    engine.set_prompt(spec())
    engine.release()
    assert not engine.loaded and engine.spec is not None
    with pytest.raises(RuntimeError):
        engine.detect(np.zeros((4, 4, 3), np.uint8), 4, 4, 0.25)
    engine.clear()
    assert engine.spec is None
    assert engine.status()["target"] is None


# --- VisionRunner ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Frame:
    jpeg: bytes
    seq: int
    at: float


class FakeCamera:
    def __init__(self):
        self.frame = None

    def latest(self):
        return self.frame


def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_runner_detects_on_the_newest_frame_and_stop_releases_the_model(tmp_path):
    engine, loaded, _ = make_engine(tmp_path)
    camera = FakeCamera()
    runner = VisionRunner(engine, camera)
    with pytest.raises(RuntimeError, match="Activate Tab 1"):
        runner.set_prompt(spec())
    runner.start()
    try:
        runner.set_prompt(spec())
        camera.frame = Frame(jpeg_bytes(), 1, time.monotonic())
        assert wait_for(lambda: runner.status()["last"] is not None)
        last = runner.status()["last"]
        assert last["frame_seq"] == 1 and last["detections"][0]["label"] == "keys"
        scanned = runner.status()["frames_scanned"]
        time.sleep(0.1)
        assert runner.status()["frames_scanned"] == scanned  # same frame is not re-processed
        camera.frame = Frame(jpeg_bytes(), 2, time.monotonic())
        assert wait_for(lambda: runner.status()["last"]["frame_seq"] == 2)
        runner.set_conf(0.9)
        camera.frame = Frame(jpeg_bytes(), 3, time.monotonic())
        assert wait_for(lambda: runner.status()["last"]["frame_seq"] == 3)
        assert runner.status()["last"]["detections"] == []
    finally:
        runner.stop()
    assert not engine.loaded and engine.spec is not None
    assert runner.status()["state"] == "stopped"

    runner.set_conf(0.25)
    runner.start()  # Tab 1 again: the kept prompt is re-encoded once, then detection resumes
    try:
        camera.frame = Frame(jpeg_bytes(), 4, time.monotonic())
        assert wait_for(lambda: (runner.status()["last"] or {}).get("frame_seq") == 4)
        assert len(loaded) == 2
    finally:
        runner.stop()


def test_runner_idles_without_a_target_and_clear_stops_detection(tmp_path):
    engine, _, _ = make_engine(tmp_path)
    camera = FakeCamera()
    camera.frame = Frame(jpeg_bytes(), 1, time.monotonic())
    runner = VisionRunner(engine, camera)
    runner.start()
    try:
        time.sleep(0.15)
        assert runner.status()["state"] == "idle" and runner.status()["frames_scanned"] == 0
        runner.set_prompt(spec())
        assert wait_for(lambda: runner.status()["frames_scanned"] >= 1)
        runner.clear()
        assert wait_for(lambda: runner.status()["state"] == "idle")
        assert runner.status()["last"] is None
    finally:
        runner.stop()


# --- class names (text prompts) ---------------------------------------------------------------


def test_build_text_prompt_validates_and_merges_names():
    p = build_text_prompt(["cup", " Cell  phone ", "CUP", "", "id card"], "yoloe-26s-seg.pt")
    assert p.mode == "text" and p.class_names == ("cup", "Cell phone", "id card")
    assert p.boxes == () and p.reference_bgr is None
    assert build_text_prompt("keys, wallet,keys", "yoloe-26n-seg.pt").class_names == ("keys", "wallet")
    for bad in ([], [" ", ""], ["<b>"], ["café"], 7):
        with pytest.raises(ValueError):
            build_text_prompt(bad, "yoloe-26s-seg.pt")
    with pytest.raises(ValueError, match="at most"):
        build_text_prompt([f"c{i}" for i in range(151)], "yoloe-26s-seg.pt")
    assert len(DEFAULT_CLASSES) == len({n.casefold() for n in DEFAULT_CLASSES}) == 95
    assert build_text_prompt(list(DEFAULT_CLASSES), "yoloe-26s-seg.pt").class_names == DEFAULT_CLASSES


def text_engine(tmp_path, rows):
    encoded = []

    def encode(model, names):
        encoded.append(names)
        return f"tpe{len(encoded)}"

    loaded = []

    def load(path, device):
        model = FakeModel(rows)
        loaded.append(model)
        return model

    engine = YoloeEngine(tmp_path, load_model=load, vp_predictor=FakeVP, device="cpu",
                         verify=lambda assets, name: assets / name, text_encoder=encode)
    return engine, encoded, loaded


def test_engine_detects_named_classes_from_text_and_caches_embeddings(tmp_path):
    rows = [[1, 1, 20, 20, 0.9, 2], [2, 2, 30, 30, 0.2, 0], [3, 3, 9, 9, 0.6, 1]]
    engine, encoded, loaded = text_engine(tmp_path, rows)
    spec = build_text_prompt(["person", "cup", "keys"], "yoloe-26s-seg.pt")
    result = engine.set_prompt(spec)
    assert result["mode"] == "text" and result["classes"] == ["person", "cup", "keys"] and result["boxes"] == 0
    assert loaded[0].classes == (["person", "cup", "keys"], "tpe1")
    assert loaded[0].calls == []  # no visual-prompt predict in text mode
    out = engine.detect(np.zeros((48, 64, 3), np.uint8), 64, 48, 0.25)
    assert [(d["label"], d["class_id"], d["score"]) for d in out["detections"]] == [("keys", 2, 0.9), ("cup", 1, 0.6)]
    assert list(out["best"]) == ["keys", "cup", "person"]  # strongest first
    assert engine.status()["target"]["mode"] == "text" and engine.status()["target"]["boxes"] == []

    engine.release()  # leaving Tab 1
    engine.set_prompt(spec)  # back on Tab 1: embeddings reused, the encoder is not run again
    assert encoded == [("person", "cup", "keys")] and loaded[1].classes == (["person", "cup", "keys"], "tpe1")
    engine.set_prompt(build_text_prompt(["bottle"], "yoloe-26s-seg.pt"))
    assert encoded[-1] == ("bottle",)


def test_text_hint_lists_only_the_strongest_ten_classes(tmp_path):
    rows = [[1, 1, 20, 20, 0.05 + i / 100, i] for i in range(15)]
    engine, _, _ = text_engine(tmp_path, rows)
    engine.set_prompt(build_text_prompt([f"c{i}" for i in range(20)], "yoloe-26n-seg.pt"))
    out = engine.detect(np.zeros((48, 64, 3), np.uint8), 64, 48, 0.9)
    assert out["detections"] == [] and list(out["best"]) == [f"c{i}" for i in range(14, 4, -1)]


def test_runner_encodes_the_default_classes_when_tab_one_starts(tmp_path):
    engine, encoded, _ = text_engine(tmp_path, [[1, 1, 20, 20, 0.8, 0]])
    engine.set_default(build_text_prompt(["person", "cup"], "yoloe-26s-seg.pt"))
    assert not engine.loaded and encoded == []
    camera = FakeCamera()
    camera.frame = Frame(jpeg_bytes(), 1, time.monotonic())
    runner = VisionRunner(engine, camera)
    runner.start()
    try:
        assert wait_for(lambda: (runner.status()["last"] or {}).get("frame_seq") == 1)
        assert runner.status()["last"]["detections"][0]["label"] == "person"
        assert encoded == [("person", "cup")]
    finally:
        runner.stop()


VOCAB = Path(__file__).resolve().parents[3] / ".local-runtime" / "assets" / "bpe_simple_vocab_16e6.txt.gz"


@pytest.mark.skipif(not VOCAB.exists(), reason="local CLIP vocabulary not provisioned")
def test_tokenizer_matches_clip_token_ids():
    tok = ClipTokenizer(VOCAB)
    row = tok.tokenize(["a photo of a cat"])[0]
    assert row[:7] == [49406, 320, 1125, 539, 320, 2368, 49407] and len(row) == 77 and set(row[7:]) == {0}
    assert tok.tokenize(["Cell  Phone"])[0][:4] == [49406, 5533, 1951, 49407]
    with pytest.raises(ValueError):
        tok.encode("<|endoftext|>")
