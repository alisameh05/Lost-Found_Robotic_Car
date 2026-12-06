from collections.abc import Iterator
from contextlib import contextmanager
from importlib import import_module
from io import BytesIO
from os import environ
from pathlib import Path
from queue import Queue
from threading import Event, Thread
from time import monotonic, sleep

import pytest
from PIL import Image

from backend.app.gestures import Hand, Pose, classify
from backend.app.motion import Direction, InputSample, InputScope
from backend.app.runtime import RecordsRuntime
from backend.app.simulation import load_simulation
from backend.app.storage import RecordsStorage
from backend.app.webcam import (
    MAX_CONSECUTIVE_SLOW_FRAMES,
    TRANSIENT_READ_RETRIES,
    AcquiredImage,
    ReadFrame,
    Recognition,
    Recognize,
    Webcam,
    WebcamFrame,
    encode_preview,
    open_hand_landmarker,
    open_windows_camera,
    resolve_default_windows_camera,
)
from backend.tests.test_gestures import hand
from backend.tests.test_realtime import (
    Loopback,
    WorkspaceDriver,
    arm,
    assert_stopped,
    auth,
    driving_search,
    frame,
    ready_search,
    recover_workspace,
    search_action,
    service,
    status,
    wait_for,
    wait_output,
)


class WebcamReplay:
    def __init__(self) -> None:
        self.hands: tuple[Hand, ...] = (hand(0),)
        self.capture = Event()
        self.capture.set()
        self.recognition = Event()
        self.recognition.set()
        self.preview = Event()
        self.preview.set()
        self.first_read_delay = .033
        self.label = ""
        out = BytesIO()
        Image.new("RGB", (640, 480)).save(out, "JPEG")
        self.jpeg = out.getvalue()

    @contextmanager
    def camera(self) -> Iterator[ReadFrame]:
        first = True

        def read() -> tuple[Hand, ...]:
            nonlocal first
            sleep(self.first_read_delay if first else .033)
            first = False
            if not self.capture.wait(.7):
                raise OSError("Capture disconnected")
            return self.hands

        yield read

    @contextmanager
    def recognizer(self) -> Iterator[Recognize]:
        def recognize(hands: tuple[Hand, ...]) -> Pose:
            if not self.recognition.wait(.7):
                raise OSError("Landmarker stalled")
            return classify(hands, 640, 480)

        yield recognize

    def encode(self, _image: object, label: str, _limit: int) -> bytes:
        if not self.preview.wait(.7):
            raise OSError("Preview encoding stalled")
        self.label = label
        return self.jpeg

    def pose(self, mask: int, side: str = "Left") -> None:
        self.hands = (hand(mask, side),)


@contextmanager
def replay_service(tmp_path: Path, replay: WebcamReplay) -> Iterator[Loopback]:
    def reset() -> None:
        replay.capture.set()
        replay.recognition.set()
        replay.preview.set()

    with service(tmp_path, local_gestures=True, webcam_factory=lambda p, clock: Webcam(
        p, replay.camera, replay.recognizer, replay.encode, clock,
    )) as laf:
        try:
            yield laf
        finally:
            reset()


def gesture_neutral(laf: Loopback, headers: dict[str, str], replay: WebcamReplay, side: str = "Left") -> None:
    replay.pose(0, side)
    wait_for(laf.http, "/snapshot", headers, lambda s: s["runtime"]["motion_permission"] == "Arming"
             and status(s, "DisplayedRobotVideo") == "Ready")
    # A motion generation change can precede a renewed proof of neutral.
    sleep(.16)


def test_protected_webcam_and_validated_holds_share_the_coordinator(tmp_path: Path) -> None:
    replay = WebcamReplay()
    replay.first_read_delay = .28  # A slow first frame must not cause a reopen loop.
    with replay_service(tmp_path, replay) as laf, driving_search(laf, "Gestures") as (headers, driver):
        directions: tuple[Direction, ...] = ("forward", "backward", "left", "right")
        for mask, direction, side in zip((1, 3, 7, 15), directions, ("Left", "Right", "Left", "Right"), strict=True):
            gesture_neutral(laf, headers, replay, side)
            replay.pose(mask, side)
            wait_output(laf, direction)
            if mask == 1:
                with laf.open("/video/webcam", laf.ticket(headers, "webcam-video")) as video:
                    header, _ = frame(video)
                    assert (header["source"], header["width"], header["height"]) == ("webcam", 640, 480)
                    # Encoding may stall even while the camera and recognizer work.
                    replay.preview.clear()
                    sleep(.82)
                    wait_output(laf, "forward")
                # Losing the preview consumer does not turn healthy recognition into a fault.
                wait_output(laf, "forward")
                replay.pose(3, side)
                changed = monotonic()
                assert_stopped(laf, "InputInvalid")
                assert monotonic() - changed < .18
                sleep(.18)
                wait_output(laf, None)
                replay.preview.set()
            else:
                replay.pose(0, side)
                wait_output(laf, None)
            snapshot = wait_for(laf.http, "/snapshot", headers)
            assert snapshot["active_session"]["id"] == driver.session["id"]
            assert snapshot["active_session"]["state"] == "Searching"
            assert status(snapshot, "Webcam") == "Ready"

        gesture_neutral(laf, headers, replay)
        replay.pose(1)
        wait_output(laf, "forward")
        replay.pose(31)
        wait_output(laf, None)
        for invalid in ((), (hand(0), hand(1)), (hand(1),)):
            replay.hands = invalid
            sleep(.18)
            wait_output(laf, None)
        assert not wait_for(laf.http, "/snapshot", headers)["failures"]


@pytest.mark.parametrize("path", ["capture", "recognition"])
def test_required_webcam_loss_pauses_and_held_pose_needs_new_neutral(tmp_path: Path, path: str) -> None:
    replay = WebcamReplay()
    with replay_service(tmp_path, replay) as laf, driving_search(laf, "Gestures") as (headers, _):
        gesture_neutral(laf, headers, replay)
        replay.pose(1)
        wait_output(laf, "forward")
        lost = getattr(replay, path)
        lost.clear()
        assert_stopped(laf, "InputInvalid" if path == "recognition" else "InputUnavailable")
        paused = wait_for(laf.http, "/snapshot", headers,
                          lambda s: s["active_session"]["state"] == "Paused" and bool(s["failures"]))
        assert status(paused, "Webcam") == "Unavailable"
        [failure] = paused["failures"]
        assert failure["cause"] == "InputUnavailable" and not failure["restored"]
        if path == "recognition":
            # A healthy capture still supplies a protected preview during loss of recognition.
            with laf.open("/video/webcam", laf.ticket(headers, "webcam-video")) as video:
                assert frame(video)[0]["source"] == "webcam"
        with recover_workspace(laf, paused["active_session"]) as (owner, driver):
            lost.set()
            restored = wait_for(laf.http, "/snapshot", owner, lambda s: s["failures"][0]["restored"])
            assert not restored["readiness"]["can_resume"]
            ack = search_action(laf, owner, driver, "acknowledge", restored["active_session"]["revision"],
                                failure_ids=[failure["failure_id"]])
            assert ack.status_code == 200, ack.text
            ready = wait_for(laf.http, "/snapshot", owner, lambda s: s["readiness"]["can_resume"])
            resume = search_action(laf, owner, driver, "resume", ready["active_session"]["revision"])
            assert resume.status_code == 200, resume.text
            sleep(.35)
            wait_output(laf, None)
            gesture_neutral(laf, owner, replay)
            replay.pose(2)
            wait_output(laf, "forward")


def test_missing_selected_camera_blocks_gestures_and_leaves_controller_ready(tmp_path: Path) -> None:
    with service(tmp_path, local_gestures=True) as laf, driving_search(laf) as (headers, _):
        assert status(wait_for(laf.http, "/snapshot", headers), "Webcam") == "Unavailable"
        arm(laf, headers)


def test_realtime_reads_an_admitted_webcam_result_before_the_input_poll(tmp_path: Path) -> None:
    composition = load_simulation("local-gestures-v1")
    assert composition
    now = 1.0

    def clock() -> float:
        return now

    runtime = RecordsRuntime(RecordsStorage(tmp_path, monotonic=clock))
    router = runtime.enable_realtime(composition, "NOT_READY", lambda *_: None, lambda _: None)
    replay = WebcamReplay()
    adapter = Webcam(composition.profile, replay.camera, replay.recognizer, replay.encode, clock)
    router.webcam = adapter
    scope = InputScope(runtime.boot_id, "session", 1)
    frame = WebcamFrame("current", 2, 0.9, scope, replay.hands)
    adapter._frame = frame
    adapter._last_recognized = frame.epoch, frame.at
    adapter._result = Recognition(frame, "forward", "1 finger - forward")
    interruption = InputSample(scope, 0.82, "invalid")
    adapter._interruption = interruption
    router._input_deadlines["Webcam"] = 0.99
    router._readiness["Webcam"] = True

    assert router.component_cause("Webcam") is None
    assert router._input_deadlines["Webcam"] == 0.99
    assert adapter.observe(scope).input == interruption

    adapter._frame = WebcamFrame("reopened", 1, 0.95, scope, replay.hands)
    assert router.component_cause("Webcam") == "NOT_READY"
    adapter._frame = frame
    now = 1.2
    assert router.component_cause("Webcam") == "NOT_READY"


def test_overlapped_recognition_proves_health_without_authorizing_motion() -> None:
    composition = load_simulation("local-gestures-v1")
    assert composition
    captures: Queue[str] = Queue()
    acquiring, old_started, old_finish, newer_published, newer_started, newer_finish = (Event() for _ in range(6))

    @contextmanager
    def camera() -> Iterator[ReadFrame]:
        def read() -> str:
            acquiring.set()
            return captures.get(timeout=.5)

        yield read

    @contextmanager
    def recognizer() -> Iterator[Recognize]:
        def recognize(sample: str) -> Pose:
            started, finish = (old_started, old_finish) if sample == "old" else (newer_started, newer_finish)
            started.set()
            assert finish.wait(1)
            return classify((hand(1),), 640, 480)

        yield recognize

    def preview(sample: str, _label: str, _limit: int) -> bytes:
        if sample == "new":
            newer_published.set()
        return b"preview"

    now = 1.0
    scope = InputScope("boot", "session", 1)
    adapter = Webcam(composition.profile, camera, recognizer, preview, lambda: now)
    adapter.observe(scope)
    adapter.start()
    try:
        assert acquiring.wait(1)
        now = 1.1
        captures.put("old")
        assert old_started.wait(1)
        captures.put("new")
        assert newer_published.wait(1)
        old_finish.set()
        assert newer_started.wait(1)
        observation = adapter.observe(scope)
        assert observation.recognition_at == 1.0
        assert observation.input is None
        assert adapter.recognition_ready()
        now = 1.25
        assert not adapter.recognition_ready()
        assert adapter.observe(scope).recognition_at is None
    finally:
        old_finish.set()
        newer_finish.set()
        captures.put("stop")
        adapter.close()


def test_recorded_capture_uses_its_known_acquisition_time() -> None:
    composition = load_simulation("local-gestures-v1")
    assert composition
    replay = WebcamReplay()
    acquiring = Event()
    samples: Queue[AcquiredImage] = Queue()
    now = 1.0

    @contextmanager
    def camera() -> Iterator[ReadFrame]:
        def read() -> AcquiredImage:
            acquiring.set()
            return samples.get(timeout=0.5)

        yield read

    adapter = Webcam(composition.profile, camera, replay.recognizer, replay.encode, lambda: now)
    adapter.start()
    try:
        assert acquiring.wait(1)
        now = 1.3  # Delivery was paced for longer than the sample deadline.
        samples.put(AcquiredImage(now, replay.hands))
        deadline = monotonic() + 1
        while not adapter.recognition_ready() and monotonic() < deadline:
            sleep(0.005)
        assert adapter.observe(None).recognition_at == 1.3
        now = 1.55
        assert not adapter.recognition_ready()
    finally:
        samples.put(AcquiredImage(now, replay.hands))
        adapter.close()


def test_intervening_invalid_pose_survives_latest_result_replacement() -> None:
    composition = load_simulation("local-gestures-v1")
    assert composition
    replay = WebcamReplay()
    scope = InputScope("boot", "session", 1)
    adapter = Webcam(composition.profile, replay.camera, replay.recognizer, replay.encode)

    def wait_label(label: str) -> None:
        deadline = monotonic() + 2
        while replay.label != label and monotonic() < deadline:
            sleep(.005)
        assert replay.label == label

    adapter.observe(scope)
    replay.pose(1)
    adapter.start()
    try:
        wait_label("1 finger - forward")
        adapter.observe(scope)
        assert adapter.observe(scope).input.intent == "forward"
        replay.hands = ()
        wait_label("No hand detected")
        replay.pose(1)
        wait_label("1 finger - forward")
        assert adapter.observe(scope).input.intent == "invalid"
        assert adapter.observe(scope).input.intent == "forward"
        new_scope = InputScope("boot", "session", 2)
        handoff = adapter.observe(new_scope)
        assert handoff.recognition_at is not None and handoff.input is None
    finally:
        adapter.close()


def test_pinned_landmarker_and_preview_on_recorded_images(monkeypatch: pytest.MonkeyPatch) -> None:
    directory = environ.get("LAF_TEST_GESTURE_ASSETS")
    if not directory:
        pytest.skip("Set LAF_TEST_GESTURE_ASSETS to the pinned offline assets directory.")
    assets = Path(directory)
    cv = import_module("cv2")
    np = import_module("numpy")

    def no_network(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("The pinned local Hand Landmarker must work without network access.")

    monkeypatch.setattr("socket.create_connection", no_network)
    monkeypatch.setattr("socket.getaddrinfo", no_network)
    recorded = cv.imread(str(assets / "right_hands.jpg"))
    assert recorded.shape == (382, 720, 3)
    with open_hand_landmarker(assets) as recognize:
        assert recognize(recorded).label == "Multiple hands detected"
        sample = recorded[:, :360]
        assert (recognize(sample).side, recognize(sample).count) == ("Right", 5)
        other = recognize(cv.flip(sample, 1))
        assert (other.side, other.count) == ("Left", 5)
        assert recognize(np.zeros((480, 640, 3), dtype=np.uint8)).label == "No hand detected"

    raw = np.zeros((480, 640, 3), dtype=np.uint8)
    raw[:, :320] = [255, 80, 0]
    copy = raw.copy()
    preview = Image.open(BytesIO(encode_preview(raw, "5 fingers - unsupported", 125_000)))
    assert preview.size == (640, 480)
    assert preview.getpixel((540, 100))[2] > 230 and preview.getpixel((100, 100))[2] < 15
    assert np.array_equal(raw, copy)


def test_resolve_default_windows_camera_prefers_explicit_override(monkeypatch: pytest.MonkeyPatch) -> None:
    devices = [
        (0, "Integrated Webcam", r"\\?\usb#integrated"),
        (1, "USB Camera", r"\\?\usb#external"),
    ]
    monkeypatch.setattr("backend.app.webcam.directshow_devices", lambda: devices)
    assert resolve_default_windows_camera(r"\\?\usb#explicit") == r"\\?\usb#explicit"


def test_resolve_default_windows_camera_selects_single_or_unique_integrated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "backend.app.webcam.directshow_devices",
        lambda: [(0, "Broken", ""), (1, "USB Camera", r"\\?\usb#only")],
    )
    assert resolve_default_windows_camera(None) == r"\\?\usb#only"
    assert resolve_default_windows_camera("") == r"\\?\usb#only"

    monkeypatch.setattr(
        "backend.app.webcam.directshow_devices",
        lambda: [
            (0, "OBS Virtual Camera", r"\\?\obs"),
            (1, "HP TrueVision INTEGRATED HD", r"\\?\usb#integrated"),
        ],
    )
    assert resolve_default_windows_camera(None) == r"\\?\usb#integrated"


@pytest.mark.parametrize("devices", [
    [],
    [(0, "No Path", "")],
    [(0, "USB Camera A", r"\\?\usb#a"), (1, "USB Camera B", r"\\?\usb#b")],
    [(0, "Integrated Cam 1", r"\\?\usb#i1"), (1, "Integrated Cam 2", r"\\?\usb#i2")],
])
def test_resolve_default_windows_camera_fails_closed_when_absent_or_ambiguous(
    monkeypatch: pytest.MonkeyPatch, devices: list[tuple[int, str, str]],
) -> None:
    monkeypatch.setattr("backend.app.webcam.directshow_devices", lambda: devices)
    resolved = resolve_default_windows_camera(None)
    assert resolved is None
    with pytest.raises(OSError):
        with open_windows_camera(resolved):
            pass


def test_single_slow_midstream_frame_preserves_epoch_while_sustained_stalls_rotate() -> None:
    composition = load_simulation("local-gestures-v1")
    assert composition
    now = 1.0
    read_queue: Queue[tuple[float, object]] = Queue()
    frame_ready = Event()

    @contextmanager
    def camera() -> Iterator[ReadFrame]:
        def read() -> object:
            nonlocal now
            delta, payload = read_queue.get(timeout=1.0)
            now += delta
            frame_ready.set()
            return payload

        yield read

    @contextmanager
    def recognizer() -> Iterator[Recognize]:
        yield lambda _bgr: Pose("No hand detected")

    adapter = Webcam(composition.profile, camera, recognizer, lambda _bgr, _lbl, _lim: b"jpg", lambda: now)
    adapter.start()
    try:
        # 1. Timely initial frame establishes epoch1.
        read_queue.put((0.03, object()))
        deadline = monotonic() + 1.5
        while not adapter.recognition_ready() and monotonic() < deadline:
            sleep(0.005)
        assert adapter._frame is not None
        epoch1 = adapter._frame.epoch
        seq1 = adapter._frame.sequence

        # 2. A single slow read (>= 240 ms) is discarded (failing closed) without rotating epoch.
        frame_ready.clear()
        read_queue.put((0.30, object()))
        assert frame_ready.wait(1.0)
        sleep(0.02)
        assert not adapter.recognition_ready()
        assert adapter._frame is not None and adapter._frame.epoch == epoch1 and adapter._frame.sequence == seq1

        # 3. Next timely frame resumes seamlessly on the same stream epoch.
        frame_ready.clear()
        read_queue.put((0.03, object()))
        deadline = monotonic() + 1.5
        while not adapter.recognition_ready() and monotonic() < deadline:
            sleep(0.005)
        assert adapter._frame is not None
        assert adapter._frame.epoch == epoch1
        assert adapter._frame.sequence == seq1 + 1

        # 4. Sustained consecutive slow reads clear capture and rotate stream epoch.
        for _ in range(MAX_CONSECUTIVE_SLOW_FRAMES):
            frame_ready.clear()
            read_queue.put((0.30, object()))
            assert frame_ready.wait(1.0)
        deadline = monotonic() + 1.0
        while adapter._frame is not None and monotonic() < deadline:
            sleep(0.005)
        assert adapter._frame is None

        read_queue.put((0.03, object()))
        deadline = monotonic() + 1.5
        while not adapter.recognition_ready() and monotonic() < deadline:
            sleep(0.005)
        assert adapter._frame is not None and adapter._frame.epoch != epoch1
    finally:
        read_queue.put((0.01, object()))
        adapter.close()


def test_slow_streak_reopen_waits_for_retry_seconds_and_wakes_on_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    composition = load_simulation("local-gestures-v1")
    assert composition is not None
    monkeypatch.setattr("backend.app.webcam.RETRY_SECONDS", 0.2)
    now = 1.0
    read_queue: Queue[tuple[float, object]] = Queue()
    open_count = 0
    released = Event()
    reopened = Event()

    @contextmanager
    def camera() -> Iterator[ReadFrame]:
        nonlocal open_count
        open_count += 1
        if open_count == 2:
            reopened.set()

        def read() -> object:
            nonlocal now
            delta, payload = read_queue.get(timeout=1.0)
            now += delta
            return payload

        try:
            yield read
        finally:
            if open_count == 1:
                released.set()

    @contextmanager
    def recognizer() -> Iterator[Recognize]:
        yield lambda _bgr: Pose("No hand detected")

    adapter = Webcam(composition.profile, camera, recognizer, lambda _b, _l, _lim: b"jpg", lambda: now)
    adapter.start()
    try:
        read_queue.put((0.03, object()))
        deadline = monotonic() + 1.0
        while not adapter.recognition_ready() and monotonic() < deadline:
            sleep(0.005)
        for _ in range(MAX_CONSECUTIVE_SLOW_FRAMES):
            read_queue.put((0.30, object()))
        assert released.wait(1.0)
        assert not reopened.wait(0.08)
        assert open_count == 1
        read_queue.put((0.03, object()))
        assert reopened.wait(1.0)
        assert open_count == 2
    finally:
        read_queue.put((0.01, object()))
        adapter.close()


def test_open_windows_camera_sets_buffersize_and_retries_transient_empty_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    np = pytest.importorskip("numpy")
    valid_bgr = np.zeros((480, 640, 3), dtype=np.uint8)
    wrong_bgr = np.zeros((240, 320, 3), dtype=np.uint8)
    responses: list[tuple[bool, object]] = [
        *[(False, None) for _ in range(TRANSIENT_READ_RETRIES)],
        (True, valid_bgr),
        *[(False, None) for _ in range(TRANSIENT_READ_RETRIES + 1)],
    ]
    set_calls: list[tuple[int, int]] = []

    class FakeCapture:
        def __init__(self, _index: int, _backend: int) -> None:
            self.opened = True

        def isOpened(self) -> bool:
            return self.opened

        def getBackendName(self) -> str:
            return "DSHOW"

        def set(self, prop: int, value: int) -> bool:
            set_calls.append((prop, value))
            return True

        def read(self) -> tuple[bool, object]:
            return responses.pop(0)

        def release(self) -> None:
            self.opened = False

    class FakeCv2:
        __version__ = "4.11.0"
        CAP_DSHOW = 700
        CAP_PROP_FRAME_WIDTH = 3
        CAP_PROP_FRAME_HEIGHT = 4
        CAP_PROP_FPS = 5
        CAP_PROP_BUFFERSIZE = 38
        VideoCapture = FakeCapture

    monkeypatch.setattr("backend.app.webcam.version", lambda _pkg: "4.11.0.86")
    monkeypatch.setattr("backend.app.webcam.import_module", lambda _name: FakeCv2)
    monkeypatch.setattr("backend.app.webcam.directshow_devices", lambda: [(0, "Integrated Camera", r"\\?\usb#cam")])
    monkeypatch.setattr("backend.app.webcam.sleep", lambda _s: None)

    with open_windows_camera(r"\\?\usb#cam") as read:
        assert (FakeCv2.CAP_PROP_BUFFERSIZE, 1) in set_calls
        frame = read()
        assert frame is valid_bgr
        with pytest.raises(OSError):
            read()

    # Wrong frame dimensions must fail immediately without retrying.
    responses[:] = [(True, wrong_bgr), (True, valid_bgr)]
    with open_windows_camera(r"\\?\usb#cam") as read:
        with pytest.raises(OSError):
            read()
        assert len(responses) == 1


def test_ble_terminal_profiles_relax_webcam_deadline_while_preserving_other_profiles() -> None:
    for profile_name in ("ble-terminal-v1", "ble-terminal-camera-v1"):
        sim = load_simulation(profile_name)
        assert sim is not None
        assert sim.profile.bound("input_sample_deadline_ms") == 500
        assert sim.controller_deadline_ms == 180

    for strict_name in ("local-gestures-v1", "phase-06-v1"):
        sim = load_simulation(strict_name)
        assert sim is not None
        assert sim.profile.bound("input_sample_deadline_ms") == 240


def test_faster_capture_than_recognition_stabilizes_holds_and_stops_without_starvation() -> None:
    composition = load_simulation("local-gestures-v1")
    assert composition is not None
    hands: tuple[Hand, ...] = (hand(0),)
    labels: list[str] = []

    @contextmanager
    def camera() -> Iterator[ReadFrame]:
        def read() -> tuple[Hand, ...]:
            sleep(0.030)
            return hands

        yield read

    @contextmanager
    def recognizer() -> Iterator[Recognize]:
        def recognize(sample: tuple[Hand, ...]) -> Pose:
            sleep(0.055)
            return classify(sample, 640, 480)

        yield recognize

    def encode(_bgr: object, label: str, _limit: int) -> bytes:
        labels.append(label)
        return b"jpg"

    scope = InputScope("boot", "session", 1)
    adapter = Webcam(composition.profile, camera, recognizer, encode)
    adapter.observe(scope)
    adapter.start()
    try:
        deadline = monotonic() + 1.5
        neutral_seen = False
        while monotonic() < deadline:
            obs = adapter.observe(scope)
            if obs.input and obs.input.intent == "neutral":
                neutral_seen = True
                break
            sleep(0.015)
        assert neutral_seen, f"Expected neutral under 33fps/18Hz overlap; labels={labels[-5:]}"

        hands = (hand(1),)
        deadline = monotonic() + 1.5
        forward_seen = False
        while monotonic() < deadline:
            obs = adapter.observe(scope)
            if obs.input and obs.input.intent == "forward":
                forward_seen = True
                break
            sleep(0.015)
        assert forward_seen, f"Expected forward under 33fps/18Hz overlap; labels={labels[-5:]}"

        # Sustain hold across multiple overlapped capture frames without false invalid drops.
        hold_until = monotonic() + 0.25
        while monotonic() < hold_until:
            obs = adapter.observe(scope)
            assert obs.input is not None and obs.input.intent == "forward"
            assert adapter.recognition_ready()
            sleep(0.015)
        assert "Gesture recognition unavailable" not in labels[-3:]

        # Losing the hand still stops immediately.
        hands = ()
        deadline = monotonic() + 1.0
        stopped = False
        while monotonic() < deadline:
            obs = adapter.observe(scope)
            if obs.input and obs.input.intent == "invalid":
                stopped = True
                break
            sleep(0.015)
        assert stopped
    finally:
        adapter.close()


def test_close_waits_for_camera_release_after_in_flight_read() -> None:
    composition = load_simulation("local-gestures-v1")
    assert composition is not None
    released = Event()
    reading = Event()

    @contextmanager
    def camera() -> Iterator[ReadFrame]:
        def read() -> tuple[Hand, ...]:
            reading.set()
            sleep(0.28)
            return (hand(0),)

        try:
            yield read
        finally:
            sleep(0.08)
            released.set()

    @contextmanager
    def recognizer() -> Iterator[Recognize]:
        yield lambda sample: classify(sample, 640, 480)

    adapter = Webcam(composition.profile, camera, recognizer, lambda _b, _l, _lim: b"jpg")
    adapter.start()
    try:
        assert reading.wait(1.0)
    finally:
        adapter.close()
    assert released.is_set()


def test_readiness_and_can_start_gestures_follow_camera_loss_and_recovery_without_restart(
    tmp_path: Path,
) -> None:
    replay = WebcamReplay()
    camera_available = False
    open_calls = 0

    @contextmanager
    def toggleable_camera() -> Iterator[ReadFrame]:
        nonlocal open_calls
        open_calls += 1
        if not camera_available:
            raise OSError("Camera unplugged or busy")

        def read() -> tuple[Hand, ...]:
            sleep(0.033)
            if not camera_available:
                raise OSError("Camera disconnected mid-stream")
            return replay.hands

        yield read

    lease: dict[str, object] = {}
    with service(
        tmp_path,
        local_gestures=True,
        webcam_factory=lambda p, clock: Webcam(p, toggleable_camera, replay.recognizer, replay.encode, clock),
    ) as laf, ready_search(laf, acquired=lease) as (owner, _start, events, video):
        headers = auth(owner)
        driver = WorkspaceDriver(owner, lease, events, video)
        worker = Thread(target=driver.run, daemon=True)
        observer = Thread(target=driver.observe_events, daemon=True)
        worker.start()
        observer.start()
        try:
            # 1. Start-up with camera missing/busy: Gestures blocked, Controller unaffected.
            startup = wait_for(laf.http, "/snapshot", headers, lambda s: status(s, "RobotVideo") == "Ready"
                               and status(s, "Controller") == "Ready")
            assert status(startup, "Webcam") == "Unavailable"
            assert not startup["readiness"]["can_start"]["Gestures"]
            assert startup["readiness"]["can_start"]["Controller"]

            # 2. Camera connects without restarting backend -> Webcam Ready and can_start.Gestures True.
            camera_available = True
            ready = wait_for(laf.http, "/snapshot", headers, lambda s: status(s, "Webcam") == "Ready"
                             and s["readiness"]["can_start"]["Gestures"])
            assert ready["readiness"]["can_start"]["Controller"]

            # 3. Camera unplugged/busy mid-stream -> Webcam Unavailable, can_start.Gestures False, Controller True.
            camera_available = False
            lost = wait_for(laf.http, "/snapshot", headers, lambda s: status(s, "Webcam") == "Unavailable")
            assert not lost["readiness"]["can_start"]["Gestures"]
            assert lost["readiness"]["can_start"]["Controller"]

            # 4. Camera returns without restart -> Webcam Ready and can_start.Gestures True again.
            opens_before = open_calls
            camera_available = True
            recovered = wait_for(laf.http, "/snapshot", headers, lambda s: status(s, "Webcam") == "Ready"
                                 and s["readiness"]["can_start"]["Gestures"])
            assert open_calls > opens_before
            assert recovered["readiness"]["can_start"]["Controller"]
        finally:
            driver.stop.set()
            video.close()
            worker.join(2)
            observer.join(2)


def test_intervening_neutral_preserves_motion_arming_while_invalid_and_stale_frames_stop() -> None:
    composition = load_simulation("local-gestures-v1")
    assert composition is not None
    hands: tuple[Hand, ...] = (hand(1),)

    @contextmanager
    def camera() -> Iterator[ReadFrame]:
        def read() -> tuple[Hand, ...]:
            sleep(0.030)
            return hands

        yield read

    @contextmanager
    def recognizer() -> Iterator[Recognize]:
        def recognize(sample: tuple[Hand, ...]) -> Pose:
            sleep(0.045)
            return classify(sample, 640, 480)

        yield recognize

    scope = InputScope("boot", "session", 1)
    adapter = Webcam(composition.profile, camera, recognizer, lambda _b, _l, _lim: b"jpg")
    adapter.observe(scope)
    adapter.start()
    try:
        # 1. Neutral followed by immediate transition to 1 finger without missing neutral step.
        hands = (hand(0),)
        deadline = monotonic() + 1.5
        while monotonic() < deadline:
            obs = adapter.observe(scope)
            if obs.input and obs.input.intent == "neutral":
                break
            sleep(0.015)
        assert obs.input is not None and obs.input.intent == "neutral"

        # Transition 0 -> 1 -> 0 -> 1 before polling: an intervening neutral keeps neutral
        # semantics ("neutral" rather than "invalid") while multi-hand stops immediately.
        hands = (hand(1),)
        deadline = monotonic() + 1.5
        while monotonic() < deadline:
            obs = adapter.observe(scope)
            if obs.input and obs.input.intent == "forward":
                break
            sleep(0.015)
        assert obs.input is not None and obs.input.intent == "forward"

        # Multi-hand stops immediately.
        hands = (hand(0), hand(1))
        deadline = monotonic() + 1.0
        while monotonic() < deadline:
            obs = adapter.observe(scope)
            if obs.input and obs.input.intent == "invalid":
                break
            sleep(0.015)
        assert obs.input is not None and obs.input.intent == "invalid"
    finally:
        adapter.close()


def test_neutral_interruption_before_settling_reports_neutral_instead_of_invalid() -> None:
    composition = load_simulation("local-gestures-v1")
    assert composition is not None
    captures: Queue[AcquiredImage] = Queue()
    recognized = Event()
    count = 0

    @contextmanager
    def camera() -> Iterator[ReadFrame]:
        def read() -> AcquiredImage:
            return captures.get(timeout=1.0)

        yield read

    @contextmanager
    def recognizer() -> Iterator[Recognize]:
        def recognize(sample: tuple[Hand, ...]) -> Pose:
            nonlocal count
            count += 1
            pose = classify(sample, 640, 480)
            if count == 3:
                recognized.set()
            return pose

        yield recognize

    now = 1.0
    scope = InputScope("boot", "session", 1)
    adapter = Webcam(composition.profile, camera, recognizer, lambda _b, _l, _lim: b"jpg", lambda: now)
    adapter.observe(scope)
    adapter.start()
    try:
        for t, pose_hands in [(1.00, (hand(0),)), (1.07, (hand(0),)), (1.10, (hand(1),))]:
            now = t
            captures.put(AcquiredImage(t, pose_hands))
            sleep(0.02)
        assert recognized.wait(1.0)
        sleep(0.02)
        # Before polling observe(), neutral (at 1.07) was followed by settling (at 1.10).
        # The queued interruption must preserve "neutral" rather than downgrading to "invalid".
        obs = adapter.observe(scope)
        assert obs.input is not None and obs.input.intent == "neutral"
    finally:
        captures.put(AcquiredImage(now, ()))
        adapter.close()


def test_native_imports_are_serialized_across_capture_and_recognizer_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    import backend.app.webcam as webcam_mod

    active = 0
    max_concurrent = 0
    guard = threading.Lock()
    both_entered = threading.Barrier(2, timeout=2.0)

    def fake_import(name: str) -> object:
        nonlocal active, max_concurrent
        with guard:
            active += 1
            max_concurrent = max(max_concurrent, active)
        sleep(0.03)
        with guard:
            active -= 1
        return object()

    monkeypatch.setattr(webcam_mod, "import_module", fake_import)

    errors: list[BaseException] = []

    def worker(name: str) -> None:
        try:
            both_entered.wait()
            webcam_mod._import_native(name)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=("cv2",)), threading.Thread(target=worker, args=("mediapipe",))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=2.0)
    assert not errors
    assert max_concurrent == 1
