"""Versioned fixture composition and bounded observations for the connected preview."""

import json
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from secrets import token_urlsafe
from types import MappingProxyType
from typing import Literal, Protocol

from jsonschema import Draft202012Validator  # type: ignore[import-untyped]
from PIL import Image

from .http import BODY_LIMIT, HttpError, json_fields, reject_nonfinite
from .motion import CommandSink, InputSample, InputScope, LiveCommandSink, controller_intent, gesture_intent
from .registration_input import SAFE_INTEGER

FIXTURES = Path(__file__).with_name("preview_fixture")
PROFILE_NAME = "fixture-v1"
REVIEW_PROFILE_NAME = "fixture-review-v1"
LOCAL_VISION_PROFILE_NAME = "local-yoloe-v1"
PROFILE_FIELDS = Path(__file__).resolve().parents[1] / "contracts" / "v1" / "schemas.json"
Source = Literal["robot", "webcam"]
LOCAL_GESTURES_PROFILE_NAME = "local-gestures-v1"
LOCAL_CONTROLLER_PROFILE_NAME = "local-controller-v1"
PHASE_06_PROFILE_NAME = "phase-06-v1"
BLE_TERMINAL_PROFILE_NAME = "ble-terminal-v1"
BLE_TERMINAL_CAMERA_PROFILE_NAME = "ble-terminal-camera-v1"
SOURCES: tuple[Source, ...] = ("robot", "webcam")
ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
PROXIMITY_BOUNDS = frozenset({
    "proximity_sample_deadline_ms", "proximity_warning_mm", "proximity_clear_mm",
    "proximity_clear_samples", "proximity_max_distance_mm",
})


class IncompatibleProfile(ValueError):
    pass


def contract_definitions() -> dict[str, object]:
    definitions: dict[str, object] = json.loads(PROFILE_FIELDS.read_text(encoding="utf-8"))["$defs"]
    return definitions


@dataclass(frozen=True)
class QualificationProfile:
    values: Mapping[str, int | str]
    frontend: Mapping[str, int | str]

    def bound(self, key: str) -> int:
        return int(self.values[key])

    @classmethod
    def validate(
        cls, document: object, evidence: bytes, interfaces: bytes, *, kind: Literal["Fixture", "Device"] = "Fixture",
    ) -> "QualificationProfile":
        if isinstance(document, dict) and (
            document.get("protocol_version") != 1 or document.get("evidence_kind") != kind
        ):
            raise IncompatibleProfile("The qualification profile is incompatible.")
        definitions = contract_definitions()
        if kind == "Device":
            # The local Device bundle can omit unqualified advisory bounds.
            # The exported v1 schema and safe frontend subset stay intact.
            schema = definitions["QualificationProfile"]
            assert isinstance(schema, dict)
            definitions["QualificationProfile"] = {
                **schema, "required": [key for key in schema["required"] if key not in PROXIMITY_BOUNDS],
            }
            if isinstance(document, dict):
                document = {key: value for key, value in document.items() if key not in PROXIMITY_BOUNDS
                            or (type(value) is int and 1 <= value <= SAFE_INTEGER)}
        validator = Draft202012Validator({"$defs": definitions, "$ref": "#/$defs/QualificationProfile"})
        if not isinstance(document, dict) or not validator.is_valid(document):
            raise ValueError("The qualification profile is invalid.")
        # JSON Schema accepts integer-valued floats. The wire contract requires actual integers.
        if type(document["protocol_version"]) is not int or any(type(v) not in (int, str) for v in document.values()):
            raise ValueError("The qualification profile contains an invalid integer.")
        if document["evidence_manifest_sha256"] != sha256(evidence).hexdigest() or (
            document["device_protocol_manifest_sha256"] != sha256(interfaces).hexdigest()
        ):
            raise ValueError("The qualification manifests do not match the profile.")
        p = document
        if not ID.fullmatch(p["profile_id"]):
            raise ValueError("The qualification profile ID is invalid.")
        if not (
            max(p["max_frame_width"], p["max_frame_height"]) <= p["max_frame_pixels"]
            and p["max_header_bytes"] + 4 < p["max_frame_bytes"] <= 16 * 1024**2
            and p["max_frame_pixels"] <= 20_000_000
            and p["max_event_message_bytes"] <= p["event_queue_bytes"] <= 8 * 1024**2
            and p["max_client_message_bytes"] <= BODY_LIMIT
            and p["event_queue_messages"] <= 1024
            and p["heartbeat_interval_ms"] < p["heartbeat_deadline_ms"]
            and p["command_renewal_interval_ms"] < min(p["challenge_lifetime_ms"], p["firmware_expiry_ms"])
            and p["clock_uncertainty_limit_us"] <= p["camera_sync_max_rtt_us"]
            and p["clock_uncertainty_limit_us"] < p["capture_age_limit_ms"] * 1000
        ):
            raise ValueError("The qualification profile bounds are inconsistent.")
        if kind == "Fixture" and not (
            p["proximity_warning_mm"] < p["proximity_clear_mm"] <= p["proximity_max_distance_mm"]
        ):
            raise ValueError("The fixture proximity bounds are inconsistent.")
        frontend_schema = definitions["FrontendProfile"]
        assert isinstance(frontend_schema, dict)
        frontend = {name: p[name] for name in frontend_schema["required"]}
        return cls(MappingProxyType(dict(p)), MappingProxyType(frontend))


@dataclass(frozen=True)
class FixturePresence:
    scope: InputScope
    stream_epoch: str
    clock_epoch: str
    sequence: int
    association: str
    present: bool


@dataclass(frozen=True)
class Capture:
    stream_epoch: str
    clock_epoch: str
    sequence: int
    source_us: int
    observed_at: float
    age_ms: int
    width: int
    height: int
    jpeg: bytes
    presence: FixturePresence | None = None
    received_at_ms: int | None = None

    def fixture_presence(self, scope: InputScope) -> FixturePresence | None:
        sample = self.presence
        if sample and (sample.scope, sample.stream_epoch, sample.clock_epoch, sample.sequence) == (
            scope, self.stream_epoch, self.clock_epoch, self.sequence,
        ):
            return sample
        return None


@dataclass(frozen=True)
class Observation:
    robot: Capture | None
    webcam: Capture | None
    command: bool
    controller: bool
    inference: bool
    controller_sample_at: float | None = None
    gesture_sample_at: float | None = None
    controller_input: InputSample | None = None
    gesture_input: InputSample | None = None
    proximity: "ProximitySample | None" = None


class PreviewAdapter(Protocol):
    def observe(self, now: float, scope: InputScope | None = None) -> Observation: ...


@dataclass(frozen=True)
class ProximitySample:
    source_epoch: str
    sequence: int
    observed_at: float
    distance_mm: int | None


class ProximityAdvisory:
    def __init__(self, profile: QualificationProfile, minimum: int = 0):
        self.profile = profile
        self.minimum = minimum
        self.latest: ProximitySample | None = None
        self.clear_count = 0
        self.payload: dict[str, object] = {
            "state": "Unknown", "warning_latched": False, "distance_mm": None,
            "sample_seq": None, "source_epoch": None, "observed_at_ms": None,
        }

    def observe(self, sample: ProximitySample, now: float, utc: int) -> None:
        self.expire(now)
        previous = self.latest
        limit = self.profile.bound("proximity_sample_deadline_ms") / 1000
        if (not isinstance(sample.source_epoch, str) or not ID.fullmatch(sample.source_epoch) or type(sample.sequence) is not int
                or not 1 <= sample.sequence <= SAFE_INTEGER or type(sample.observed_at) not in (float, int)
                or not math.isfinite(sample.observed_at)
                or (previous is not None and sample.source_epoch == previous.source_epoch
                    and sample.sequence <= previous.sequence)):
            self.unknown()
            return
        if (previous is None or sample.source_epoch != previous.source_epoch
                or sample.sequence != previous.sequence + 1 or sample.observed_at - previous.observed_at >= limit):
            self.unknown()
        self.latest = sample
        distance = sample.distance_mm
        state = self.payload["state"]
        latched = self.payload["warning_latched"]
        if (not 0 <= now - sample.observed_at < limit or type(distance) is not int
                or not self.minimum <= distance <= self.profile.bound("proximity_max_distance_mm")):
            self.unknown()
            return
        if distance <= self.profile.bound("proximity_warning_mm"):
            state, latched = "Warning", True
        if distance >= self.profile.bound("proximity_clear_mm"):
            count = self.profile.bound("proximity_clear_samples")
            self.clear_count = min(count, self.clear_count + 1)
            if self.clear_count == count:
                state, latched = "Clear", False
        else:
            self.clear_count = 0
        if latched:
            state = "Warning"
        self.payload = {
            "state": state, "warning_latched": latched, "distance_mm": distance,
            "sample_seq": sample.sequence, "source_epoch": sample.source_epoch,
            "observed_at_ms": max(0, utc - math.ceil((now - sample.observed_at) * 1000)),
        }

    def unknown(self) -> None:
        self.clear_count = 0
        self.payload = {**self.payload, "state": "Unknown", "distance_mm": None,
                        "sample_seq": None, "source_epoch": None, "observed_at_ms": None}

    def expire(self, now: float) -> None:
        if self.latest and now - self.latest.observed_at >= self.profile.bound("proximity_sample_deadline_ms") / 1000:
            self.unknown()


@dataclass(frozen=True)
class Sample:
    jpeg: bytes
    width: int
    height: int


def dimensions_allowed(profile: QualificationProfile, width: int, height: int) -> bool:
    return (0 < width <= profile.bound("max_frame_width") and 0 < height <= profile.bound("max_frame_height")
            and width * height <= profile.bound("max_frame_pixels"))


def validate_jpeg_header(
    jpeg: bytes, profile: QualificationProfile, expected: tuple[int, int] | None = None,
) -> Sample:
    """Validate JPEG bounds and parse marker segments up to SOS without full pixel decode."""
    length = len(jpeg)
    if (
        length < 10
        or length + 4 >= profile.bound("max_frame_bytes")
        or not jpeg.startswith(b"\xff\xd8")
        or not jpeg.endswith(b"\xff\xd9")
    ):
        raise ValueError("The fixture is not a bounded JPEG.")
    offset = 2
    dimensions: tuple[int, int] | None = None
    sos_seen = False
    limit = length - 2
    while offset < limit:
        if jpeg[offset] != 0xFF:
            raise ValueError("Malformed JPEG marker alignment.")
        offset += 1
        while offset < limit and jpeg[offset] == 0xFF:
            offset += 1
        if offset >= limit:
            raise ValueError("Truncated JPEG marker.")
        marker = jpeg[offset]
        offset += 1
        if marker in (0x00, 0x01, 0xD8, 0xD9) or (0xD0 <= marker <= 0xD7) or offset + 2 > limit:
            raise ValueError("Malformed JPEG marker segment.")
        size = int.from_bytes(jpeg[offset : offset + 2], "big")
        end = offset + size
        if size < 2 or end > limit:
            raise ValueError("Malformed JPEG segment length.")
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            if dimensions is not None or size < 8:
                raise ValueError("Malformed or duplicate JPEG SOF segment.")
            height = int.from_bytes(jpeg[offset + 3 : offset + 5], "big")
            width = int.from_bytes(jpeg[offset + 5 : offset + 7], "big")
            dimensions = (width, height)
        if marker == 0xDA:
            if dimensions is None or end >= limit:
                raise ValueError("JPEG SOS marker missing valid SOF or scan data.")
            sos_seen = True
            break
        offset = end
    if not sos_seen or dimensions is None:
        raise ValueError("JPEG is missing SOF or SOS marker.")
    width, height = dimensions
    if not dimensions_allowed(profile, width, height) or (expected is not None and dimensions != expected):
        raise ValueError("The JPEG dimensions exceed the profile or do not match its metadata.")
    return Sample(jpeg, width, height)


def read_sample(jpeg: bytes, profile: QualificationProfile, expected: tuple[int, int] | None = None) -> Sample:
    if len(jpeg) + 4 >= profile.bound("max_frame_bytes") or not jpeg.endswith(b"\xff\xd9"):
        raise ValueError("The fixture is not a bounded JPEG.")
    with Image.open(BytesIO(jpeg), formats=["JPEG"]) as image:
        width, height = image.size
        if not dimensions_allowed(profile, width, height) or (expected is not None and image.size != expected):
            raise ValueError("The fixture dimensions exceed the profile or do not match its metadata.")
        image.load()
        if image.size != (width, height):
            raise ValueError("The JPEG dimensions changed during decode.")
    return Sample(jpeg, width, height)


class StaticScene:
    def __init__(self, robot: Sample | None, webcam: Sample | None = None, *, review: bool = False):
        self._samples = (robot, webcam)
        self._epochs = (token_urlsafe(18), token_urlsafe(18))
        self._sequence = 0
        self._session: str | None = None
        self._scope_started = 0.0
        self._review = review

    def observe(self, now: float, scope: InputScope | None = None) -> Observation:
        self._sequence += 1
        robot, webcam = (
            Capture(epoch, epoch, self._sequence, int(now * 1_000_000), now, 1, sample.width, sample.height,
                    sample.jpeg) if sample is not None else None
            for epoch, sample in zip(self._epochs, self._samples, strict=True)
        )
        if scope and scope.session != self._session:
            self._session, self._scope_started = scope.session, now
        elapsed = now - self._scope_started
        if scope and self._review and robot is not None:
            presence = FixturePresence(scope, robot.stream_epoch, robot.clock_epoch, robot.sequence,
                                       "fixture-wallet", not 12.0 <= elapsed % 24.0 < 18.0)
            robot = replace(robot, presence=presence)
        held = 1.2 <= elapsed < 4.2
        proximity = ProximitySample(self._epochs[0], self._sequence, now, 120 if held else 300) if scope else None
        if webcam is None:
            return Observation(robot, None, command=True, controller=False, inference=False, proximity=proximity)
        return Observation(
            robot, webcam, command=True, controller=True, inference=True,
            controller_sample_at=now, gesture_sample_at=now,
            controller_input=InputSample(scope, now, controller_intent(("forward",) if held else ())) if scope else None,
            gesture_input=InputSample(scope, now, gesture_intent(1 if held else 0)) if scope else None,
            proximity=proximity,
        )


@dataclass(frozen=True)
class InferenceSample:
    scope: InputScope | None
    frame_id: str | None
    capture: Capture | None


@dataclass(frozen=True)
class CandidateObservation:
    scope: InputScope
    frame_id: str
    stream_epoch: str
    clock_epoch: str
    capture_sequence: int
    box: tuple[float, float, float, float]
    association: str | None = None
    confidence: float = 0.85


Inference = Callable[[InferenceSample], bool | CandidateObservation]


class FixtureInference:
    """Report the wallet region in the verified robot fixture after a short search."""

    def __init__(self) -> None:
        self.session: str | None = None
        self.started = 0.0

    def __call__(self, sample: InferenceSample) -> bool | CandidateObservation:
        scope, capture = sample.scope, sample.capture
        if scope is None or capture is None or sample.frame_id is None:
            return True
        if scope.session != self.session:
            self.session, self.started = scope.session, capture.observed_at
        if capture.observed_at - self.started < 2.0:
            return True
        presence = capture.fixture_presence(scope)
        if capture.presence is not None and (presence is None or not presence.present):
            return True
        return CandidateObservation(
            scope, sample.frame_id, capture.stream_epoch, capture.clock_epoch, capture.sequence,
            (303.5, 203.5, 82.0, 40.0), presence.association if presence else None,
        )


@dataclass(frozen=True)
class Simulation:
    profile: QualificationProfile
    adapter: PreviewAdapter
    command_sink: CommandSink | LiveCommandSink | None = None
    inference: Inference | None = None
    controller_deadline_ms: int | None = None

    @property
    def controller_deadline_seconds(self) -> float:
        return (self.controller_deadline_ms or self.profile.bound("input_sample_deadline_ms")) / 1000


def load_simulation(selection: str | None, recorded_robot_jpeg: Path | None = None) -> Simulation | None:
    if selection is None:
        return None
    local_profiles = (LOCAL_VISION_PROFILE_NAME, LOCAL_GESTURES_PROFILE_NAME, LOCAL_CONTROLLER_PROFILE_NAME)
    if selection not in (
        PROFILE_NAME, REVIEW_PROFILE_NAME, PHASE_06_PROFILE_NAME,
        BLE_TERMINAL_PROFILE_NAME, BLE_TERMINAL_CAMERA_PROFILE_NAME, *local_profiles,
    ):
        raise IncompatibleProfile("The qualification profile is incompatible.")
    integrated = selection in (PHASE_06_PROFILE_NAME, BLE_TERMINAL_PROFILE_NAME, BLE_TERMINAL_CAMERA_PROFILE_NAME)
    if selection == BLE_TERMINAL_CAMERA_PROFILE_NAME:
        folder = FIXTURES / "ble_terminal_camera"
    elif selection == BLE_TERMINAL_PROFILE_NAME:
        folder = FIXTURES / "ble_terminal"
    elif selection == PHASE_06_PROFILE_NAME:
        folder = FIXTURES / "phase06"
    else:
        folder = FIXTURES
    manifests = tuple((folder / name).read_text(encoding="utf-8").encode("utf-8")
                      for name in ("evidence.json", "interfaces.json"))
    evidence, interfaces = manifests
    try:
        document = json.loads((folder / "profile.json").read_text(encoding="utf-8"),
                              object_pairs_hook=json_fields, parse_constant=reject_nonfinite)
        device_protocol = (
            json.loads(interfaces, object_pairs_hook=json_fields, parse_constant=reject_nonfinite) if integrated else None
        )
    except HttpError as exc:
        raise ValueError("The qualification profile contains invalid JSON.") from exc
    if selection in local_profiles and isinstance(document, dict):
        document["profile_id"] = selection
        if selection == LOCAL_GESTURES_PROFILE_NAME:
            # The selected camera can take nearly 100 ms per read in dim light.
            # Allow two acquisitions plus a recognition exchange before declaring loss.
            document["input_sample_deadline_ms"] = 240
    profile = QualificationProfile.validate(document, evidence, interfaces)
    if integrated:
        if profile.values["profile_id"] != selection:
            raise IncompatibleProfile("The integrated fixture profile ID is incompatible.")
        if not isinstance(device_protocol, dict):
            raise ValueError("The integrated device interface manifest is invalid.")
        if type(device_protocol.get("version")) is not int or device_protocol["version"] != 1:
            raise IncompatibleProfile("The integrated device interface version is incompatible.")
        controller_deadline = device_protocol.get("controller_sample_deadline_ms")
        if type(controller_deadline) is not int or not 0 < controller_deadline <= profile.bound("input_sample_deadline_ms"):
            raise ValueError("The integrated controller deadline is invalid.")
        robot = None
        robot_path = None if selection == BLE_TERMINAL_CAMERA_PROFILE_NAME else (
            recorded_robot_jpeg if recorded_robot_jpeg is not None else (
                FIXTURES / "robot.jpg" if selection == BLE_TERMINAL_PROFILE_NAME else None
            )
        )
        if robot_path is not None:
            try:
                limit = profile.bound("max_frame_bytes") - profile.bound("max_header_bytes") - 4
                with robot_path.open("rb") as stream:
                    jpeg = stream.read(limit + 1)
                if len(jpeg) <= limit:
                    robot = read_sample(jpeg, profile)
            except (OSError, ValueError, Image.DecompressionBombError):
                # Keep this profile active so readiness identifies the missing recording.
                pass
        return Simulation(profile, StaticScene(robot), controller_deadline_ms=controller_deadline)
    hashes = json.loads(evidence)["frames"]
    samples = []
    for source in SOURCES:
        recorded = source == "robot" and selection == LOCAL_VISION_PROFILE_NAME and recorded_robot_jpeg is not None
        path = recorded_robot_jpeg if recorded_robot_jpeg is not None and recorded else FIXTURES / f"{source}.jpg"
        with path.open("rb") as stream:
            jpeg = stream.read(profile.bound("max_frame_bytes"))
        if not recorded and hashes[source] != sha256(jpeg).hexdigest():
            raise ValueError("The sample does not match the fixture evidence.")
        samples.append(read_sample(jpeg, profile))
    review = selection == REVIEW_PROFILE_NAME
    return Simulation(profile, StaticScene(*samples, review=review), inference=FixtureInference() if review else None)


def capture_identity_valid(capture: Capture) -> bool:
    return (
        ID.fullmatch(capture.stream_epoch) is not None and ID.fullmatch(capture.clock_epoch) is not None
        and type(capture.sequence) is int and 1 <= capture.sequence <= SAFE_INTEGER
        and type(capture.source_us) is int and 0 <= capture.source_us <= SAFE_INTEGER
        and type(capture.age_ms) is int and 0 <= capture.age_ms <= SAFE_INTEGER
    )
