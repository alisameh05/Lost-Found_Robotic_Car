"""Read the selected Windows USB or Bluetooth DualShock 4 through Pygame's pinned SDL HIDAPI driver."""

import ctypes
import logging
import os
import re
import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic
from typing import Any, Literal, cast

from .config import serial_key as serial_key
from .motion import DIRECTIONS, InputSample, InputScope, Intent

LOGGER = logging.getLogger(__name__)
POLL_SECONDS = 0.015
PYGAME_VERSION = "2.6.1"
SDL_VERSION = (2, 28, 4)
SONY = 0x054C
DUALSHOCK_4 = (0x05C4, 0x09CC)
TransportKind = Literal["usb", "bluetooth"]
USB_PATH = re.compile(r"\\\\\?\\hid#vid_054c&pid_(05c4|09cc)(?:&[^#]+)?#[^#]+#\{[0-9a-f-]+\}", re.I)
BT_PATH = re.compile(
    r"\\\\\?\\hid#(?:\{00001124-0000-1000-8000-00805f9b34fb\}_)?vid&0002054c_pid[&_](05c4|09cc)(?:&[^#]+)?#[^#]+#\{[0-9a-f-]+\}",
    re.I,
)
USB_REPORT_SIZE = 64
BT_REPORT_SIZE = 78
# Windows BTHHID ReadFile pads 0x11-0x14 BT reports up to HIDP_CAPS.InputReportByteLength (547 bytes).
BT_HID_REPORT_SIZE = 547
BT_REPORT_SIZES = (BT_REPORT_SIZE, BT_HID_REPORT_SIZE)
BT_STATE_REPORT_IDS = (0x11, 0x12, 0x13, 0x14)
# The reader buffer must hold a full padded Windows Bluetooth report so reads are never truncated.
MAX_REPORT_SIZE = max(USB_REPORT_SIZE, BT_HID_REPORT_SIZE)
MAX_REPORTS = 256
INITIAL_FLUSH_LIMIT = 512
HAT: tuple[Intent, ...] = ("forward", "invalid", "right", "invalid", "backward", "invalid", "left", "invalid", "neutral")


def path_transport(path: str) -> TransportKind | None:
    if USB_PATH.fullmatch(path):
        return "usb"
    if BT_PATH.fullmatch(path):
        return "bluetooth"
    return None


@dataclass(frozen=True)
class DeviceState:
    instance: int
    serial: str
    path: str
    reports: tuple[bytes, ...] | None  # None means unavailable. An empty batch cannot refresh freshness.
    complete: bool = True  # A broken drain can only report an emergency from its valid prefix.
    transport: TransportKind = "usb"


def _decode_ps4_state_packet(report: bytes, packet_offset: int) -> tuple[int, Intent] | None:
    if report[packet_offset + 30] & 4:
        return None
    buttons = report[packet_offset + 4]
    hat = buttons & 0x0F
    if hat >= len(HAT):
        return None
    tick = int.from_bytes(report[packet_offset + 9:packet_offset + 11], "little")
    return tick, "emergency" if buttons & 0x40 else HAT[hat]


def decode_usb_report(report: bytes) -> tuple[int, Intent] | None:
    # SDL's pinned PS4 USB state report has a 1-byte ID followed by PS4StatePacket_t.
    if len(report) != USB_REPORT_SIZE or report[0] != 1:
        return None
    return _decode_ps4_state_packet(report, 1)


def decode_ps4_report(report: bytes, transport: TransportKind = "usb") -> tuple[int, Intent] | None:
    if transport == "usb":
        return decode_usb_report(report)
    if transport != "bluetooth":
        return None
    # SDL's pinned PS4 BT extended report (0x11-0x14) has 3 header bytes followed by PS4StatePacket_t.
    # Native stacks deliver 78 bytes; Windows BTHHID pads the same report with zeros to 547 bytes.
    if (
        len(report) not in BT_REPORT_SIZES
        or report[0] not in BT_STATE_REPORT_IDS
        or not (report[1] & 0x80)
    ):
        return None
    return _decode_ps4_state_packet(report, 3)


@dataclass(frozen=True)
class ControllerObservation:
    generation: int
    at: float | None
    sample: InputSample | None = None


Poll = Callable[[], tuple[DeviceState, ...]]


def same_session(left: InputScope | None, right: InputScope | None) -> bool:
    return left is not None and right is not None and (left.boot, left.session) == (right.boot, right.session)


class Controller:
    def __init__(
        self,
        serial: str | None,
        deadline: float,
        open_device: Callable[[], AbstractContextManager[Poll]],
        clock: Callable[[], float] = monotonic,
        *,
        auto_select: bool = False,
        allow_bluetooth: bool = False,
    ) -> None:
        self._explicit_serial = serial_key(serial)
        self._auto_select = bool(auto_select) and self._explicit_serial is None
        self._allow_bluetooth = bool(allow_bluetooth)
        self._bound_serial: str | None = self._explicit_serial
        self._deadline, self._open_device, self._clock = deadline, open_device, clock
        self._lock, self._stop = Lock(), Event()
        self._scope: InputScope | None = None
        self._instance: tuple[int, str] | None = None
        self._report_instance: tuple[int, str] | None = None
        self._report_tick = 0
        self._latest = ControllerObservation(0, None)
        self._emergency: InputSample | None = None
        self._interruption: InputSample | None = None
        self._last_diag: str | None = None
        self._last_error: str | None = None
        self._worker = Thread(target=self._run, name="controller-poll", daemon=True)

    @property
    def sample_deadline(self) -> float:
        return self._deadline

    def _log_transition(self, key: str, message: str, *args: object, level: int = logging.WARNING) -> None:
        if self._last_diag != key:
            self._last_diag = key
            LOGGER.log(level, message, *args)

    def start(self) -> None:
        self._worker.start()

    def close(self) -> None:
        self._stop.set()
        self._worker.join(timeout=0.2)

    def observe(self, scope: InputScope | None) -> ControllerObservation:
        with self._lock:
            self._scope = scope
            latest = self._latest
            now = self._clock()
            ready = latest.at is not None and 0 <= now - latest.at < self._deadline
            at = latest.at if ready else None
            emergency = self._emergency
            self._emergency = None
            if (emergency and scope and same_session(emergency.scope, scope)
                    and 0 <= now - emergency.at < self._deadline):
                # A valid press keeps stop-only authority within the same active session.
                return ControllerObservation(latest.generation, at, InputSample(scope, emergency.at, "emergency"))
            if not ready:
                return ControllerObservation(latest.generation, None)
            for pending in (self._interruption, latest.sample):
                if pending and pending.scope == scope and 0 <= now - pending.at < self._deadline:
                    if pending is self._interruption:
                        self._interruption = None
                    return ControllerObservation(latest.generation, at, pending)
            return ControllerObservation(latest.generation, at)

    def _publish(self, devices: tuple[DeviceState, ...], at: float, scope: InputScope | None,
                 previous_scope: InputScope | None = None) -> None:
        allowed_transports: tuple[TransportKind, ...] = ("usb", "bluetooth") if self._allow_bluetooth else ("usb",)
        with self._lock:
            previous = self._latest
            device: DeviceState | None = None
            transport: TransportKind | None = None
            bound_changed = False
            if not self._auto_select:
                matches = [item for item in devices if serial_key(item.serial) == self._explicit_serial]
                device = matches[0] if len(matches) == 1 else next((
                    old for old in matches
                    if not old.complete and (old.instance, old.path.casefold()) == self._instance
                ), None)
                if device is not None:
                    detected = path_transport(device.path)
                    if detected in allowed_transports:
                        transport = detected
                    elif detected == "bluetooth":
                        self._log_transition(
                            "bt-disabled",
                            "DualShock 4 %s connected over Bluetooth while Bluetooth is disabled",
                            device.serial,
                        )
                    else:
                        self._log_transition(
                            "unsupported-path",
                            "DualShock 4 %s has unsupported HID path %s",
                            device.serial, device.path,
                        )
                elif len(matches) > 1:
                    self._log_transition(
                        "duplicate-serial",
                        "Multiple DualShock 4 units share serial %s; failing closed",
                        self._explicit_serial,
                    )
            else:
                candidates: list[tuple[DeviceState, str, TransportKind]] = []
                for item in devices:
                    key = serial_key(item.serial)
                    detected = path_transport(item.path)
                    if key is not None and detected in allowed_transports:
                        candidates.append((item, key, detected))
                if len(candidates) == 1:
                    cand_device, cand_serial, cand_transport = candidates[0]
                    active_session = scope is not None or previous_scope is not None or self._scope is not None
                    if self._bound_serial is None or (self._bound_serial != cand_serial and not active_session):
                        bound_changed = self._bound_serial != cand_serial
                        self._bound_serial = cand_serial
                        self._report_instance = None
                        self._log_transition(
                            f"bound:{cand_serial}:{cand_transport}",
                            "Controller auto-selected DualShock 4 %s (%s)",
                            cand_serial, cand_transport,
                            level=logging.INFO,
                        )
                    if self._bound_serial == cand_serial:
                        device, transport = cand_device, cand_transport
                    else:
                        self._log_transition(
                            f"locked:{self._bound_serial}:{cand_serial}",
                            "Ignoring replacement DualShock 4 %s while active session is bound to %s",
                            cand_serial, self._bound_serial,
                        )
                else:
                    if len(candidates) > 1:
                        self._log_transition(
                            f"ambiguous:{len(candidates)}",
                            "Multiple DualShock 4 controllers detected (%d); failing closed",
                            len(candidates),
                        )
                    old = next((
                        item for item in devices
                        if not item.complete
                        and serial_key(item.serial) == self._bound_serial
                        and (item.instance, item.path.casefold()) == self._instance
                    ), None)
                    if old is not None:
                        detected = path_transport(old.path)
                        if detected in allowed_transports:
                            device, transport = old, detected

            reports = device.reports if device is not None and transport is not None else None
            if device is None or transport is None or reports is None or not 0 <= self._clock() - at < self._deadline:
                if self._instance is not None:
                    self._log_transition(
                        "unavailable",
                        "DualShock 4 %s became unavailable",
                        self._bound_serial or self._explicit_serial or "<none>",
                    )
                self._unavailable()
                return
            instance = (device.instance, device.path.casefold())
            complete = device.complete
            fresh = []
            for raw in reports:
                report = decode_ps4_report(raw, transport)
                if report is None:
                    complete = False
                    break
                tick, intent = report
                if self._report_instance == instance and not 0 < (tick - self._report_tick) % 65536 < 32768:
                    continue
                self._report_instance, self._report_tick = instance, tick
                fresh.append(intent)
            if (scope and same_session(previous_scope, scope) and same_session(scope, self._scope)
                    and "emergency" in fresh):
                self._emergency = InputSample(scope, at, "emergency")
            if not complete:
                if self._instance is not None:
                    self._log_transition(
                        "incomplete-drain",
                        "DualShock 4 %s stream became incomplete; failing closed",
                        self._bound_serial or self._explicit_serial or "<none>",
                    )
                self._unavailable()
                return
            if not fresh:
                if self._instance != instance:
                    self._unavailable()
                return
            new_connection = (
                bound_changed or self._instance != instance or previous.at is None
                or not 0 <= at - previous.at < self._deadline
            )
            generation = previous.generation + int(new_connection)
            self._instance = instance
            if new_connection:
                self._log_transition(
                    f"ready:{self._bound_serial or self._explicit_serial}:{transport}",
                    "DualShock 4 %s ready (%s)",
                    self._bound_serial or self._explicit_serial, transport,
                    level=logging.INFO,
                )
            current_scope = scope is not None and scope == previous_scope == self._scope
            if new_connection or not current_scope:
                self._interruption = None
            sample = None
            if scope is not None and current_scope:
                prior = previous.sample if not new_connection else None
                for intent in fresh:
                    sample = InputSample(scope, at, intent)
                    if (intent == "invalid" or (intent != "emergency" and prior and prior.scope == scope
                                                and prior.intent in DIRECTIONS and prior.intent != intent)):
                        # A later direction cannot hide a stop before the coordinator sees it.
                        self._interruption = sample if intent == "neutral" else InputSample(scope, at, "invalid")
                    prior = sample
            self._latest = ControllerObservation(generation, at, sample)

    def _unavailable(self) -> None:
        self._instance = None
        self._latest = ControllerObservation(self._latest.generation, None)
        self._interruption = None

    def _run(self) -> None:
        if self._explicit_serial is None and not self._auto_select:
            return
        while not self._stop.is_set():
            try:
                with self._open_device() as poll:
                    with self._lock:
                        previous_poll, previous_scope = self._clock(), self._scope
                    while not self._stop.is_set():
                        with self._lock:
                            at, scope = self._clock(), self._scope
                        if at <= previous_poll:
                            # Windows can return the same monotonic tick on adjacent wakes.
                            # Leave reports queued until they can carry a distinct timestamp.
                            self._stop.wait(POLL_SECONDS)
                            continue
                        # Reports may have accumulated since the previous drain. Use
                        # the oldest possible timestamp and pass both scope boundaries.
                        self._publish(poll(), previous_poll, scope, previous_scope)
                        self._last_error = None
                        previous_poll, previous_scope = at, scope
                        self._stop.wait(POLL_SECONDS)
            except Exception as exc:
                error_key = f"{type(exc).__name__}:{exc}"
                if self._last_error != error_key:
                    self._last_error = error_key
                    LOGGER.warning("Controller worker error: %s", exc)
                self._publish((), self._clock(), None)
                self._stop.wait(0.5)


@contextmanager
def _controller_session(
    selected_serial: str | None = None, *, allow_bluetooth: bool = False,
) -> Iterator[tuple[Poll, Callable[[dict[int, DeviceState]], list[dict[str, Any]]]]]:
    if sys.platform != "win32":
        raise OSError("The controller profile requires Windows.")
    os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
    selected = serial_key(selected_serial)
    pygame = import_module("pygame")
    if pygame.__file__ is None or pygame.version.ver != PYGAME_VERSION or pygame.get_sdl_version() != SDL_VERSION:
        raise ValueError("Install the pinned Windows Pygame/SDL runtime.")

    # Pygame supplies joystick identity and capabilities. Read ordered reports through
    # the same SDL DLL because the joystick button cache omits both report age and edges.
    sdl = ctypes.CDLL(str(Path(pygame.__file__).with_name("SDL2.dll")))
    sdl.SDL_SetHintWithPriority.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
    hints = [b"SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS", b"SDL_JOYSTICK_HIDAPI", b"SDL_JOYSTICK_HIDAPI_PS4"]
    if allow_bluetooth:
        hints.append(b"SDL_JOYSTICK_HIDAPI_PS4_RUMBLE")
    for hint in hints:
        if not sdl.SDL_SetHintWithPriority(hint, b"1", 2):  # SDL_HINT_OVERRIDE
            raise OSError("Could not enable background input and the SDL PS4 driver.")
    sdl.SDL_JoystickUpdate.argtypes = []
    sdl.SDL_JoystickUpdate.restype = None
    sdl.SDL_JoystickEventState.argtypes = [ctypes.c_int]
    sdl.SDL_JoystickEventState.restype = ctypes.c_int
    sdl.SDL_JoystickFromInstanceID.argtypes = [ctypes.c_int32]
    sdl.SDL_JoystickFromInstanceID.restype = ctypes.c_void_p
    for query in (sdl.SDL_JoystickGetSerial, sdl.SDL_JoystickPath):
        query.argtypes, query.restype = [ctypes.c_void_p], ctypes.c_char_p
    sdl.SDL_JoystickGetAttached.argtypes = [ctypes.c_void_p]
    sdl.SDL_JoystickGetAttached.restype = ctypes.c_int
    sdl.SDL_JoystickGetDeviceVendor.argtypes = [ctypes.c_int]
    sdl.SDL_JoystickGetDeviceVendor.restype = ctypes.c_uint16
    sdl.SDL_JoystickGetDeviceProduct.argtypes = [ctypes.c_int]
    sdl.SDL_JoystickGetDeviceProduct.restype = ctypes.c_uint16
    sdl.SDL_JoystickGetDeviceInstanceID.argtypes = [ctypes.c_int]
    sdl.SDL_JoystickGetDeviceInstanceID.restype = ctypes.c_int32
    sdl.SDL_hid_open_path.argtypes = [ctypes.c_char_p, ctypes.c_int]
    sdl.SDL_hid_open_path.restype = ctypes.c_void_p
    sdl.SDL_hid_read_timeout.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ubyte), ctypes.c_size_t, ctypes.c_int]
    sdl.SDL_hid_read_timeout.restype = ctypes.c_int
    sdl.SDL_hid_get_feature_report.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ubyte), ctypes.c_size_t]
    sdl.SDL_hid_get_feature_report.restype = ctypes.c_int
    sdl.SDL_hid_get_serial_number_string.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_size_t]
    sdl.SDL_hid_get_serial_number_string.restype = ctypes.c_int
    sdl.SDL_hid_close.argtypes = [ctypes.c_void_p]
    sdl.SDL_hid_close.restype = None
    pygame.joystick.init()
    handles: dict[int, tuple[str, bytes, TransportKind, int]] = {}
    joysticks: dict[int, Any] = {}
    last_reasons: dict[int, str | None] = {}
    last_logged_diag: dict[int, str] = {}
    last_enum_error: str | None = None
    try:
        sdl.SDL_JoystickEventState(0)  # SDL_IGNORE: poll current state without retaining joystick events.
        buffer = (ctypes.c_ubyte * (MAX_REPORT_SIZE + 1))()

        def log_diag(diag_state: dict[int, str]) -> None:
            nonlocal last_logged_diag
            for inst, message in diag_state.items():
                if last_logged_diag.get(inst) != message:
                    if message.startswith("ready:"):
                        LOGGER.info("HID DualShock 4 instance %d %s", inst, message)
                    else:
                        LOGGER.warning("Controller instance %d diagnostic: %s", inst, message)
            last_logged_diag = dict(diag_state)

        def open_verified_handle(instance: int, serial: str, path: bytes, transport: TransportKind) -> int | None:
            expected = serial_key(serial)
            if expected is None:
                last_reasons[instance] = "missing_serial"
                return None
            raw = cast(int | None, sdl.SDL_hid_open_path(path, 0))
            if raw is None:
                last_reasons[instance] = "hid_open_failed"
                return None
            if transport == "usb":
                # A Windows HID path can be reused. Verify Sony's serial on the actual input handle.
                feature = (ctypes.c_ubyte * USB_REPORT_SIZE)(0x12)
                length = sdl.SDL_hid_get_feature_report(raw, feature, len(feature))
                if length >= 7 and feature[0] == 0x12 and bytes(feature[1:7])[::-1].hex() == expected:
                    return raw
                last_reasons[instance] = "feature_report_mismatch"
            else:
                serial_buf = ctypes.create_unicode_buffer(64)
                if (
                    sdl.SDL_hid_get_serial_number_string(raw, serial_buf, len(serial_buf)) == 0
                    and serial_key(serial_buf.value) == expected
                ):
                    # Non-destructive calibration read helps ensure BT 0x11 extended reports are active.
                    cal = (ctypes.c_ubyte * 41)(0x05)
                    sdl.SDL_hid_get_feature_report(raw, cal, len(cal))
                    return raw
                last_reasons[instance] = "serial_mismatch"
            sdl.SDL_hid_close(raw)
            return None

        def read_reports(raw: int, limit: int = MAX_REPORTS) -> tuple[tuple[bytes, ...], bool]:
            reports: list[bytes] = []
            for _ in range(limit):
                length = sdl.SDL_hid_read_timeout(raw, buffer, len(buffer), 0)
                if length == 0:
                    return tuple(reports), True
                if length < 0:
                    break
                reports.append(bytes(buffer[:length]))
            # A saturated or broken stream can't prove that these are current reports.
            return tuple(reports), False

        def evaluate_joystick(index: int, joystick: Any) -> tuple[int, str, bytes, TransportKind | None, str | None]:
            instance = int(sdl.SDL_JoystickGetDeviceInstanceID(index))
            handle = sdl.SDL_JoystickFromInstanceID(instance)
            if not handle or not sdl.SDL_JoystickGetAttached(handle):
                return instance, "", b"", None, "not_attached"
            serial = cast(bytes, sdl.SDL_JoystickGetSerial(handle) or b"").decode("ascii", errors="replace")
            path_bytes = cast(bytes, sdl.SDL_JoystickPath(handle) or b"")
            path = path_bytes.decode("utf-8", errors="replace")
            guid = bytes.fromhex(joystick.get_guid())
            is_hidapi = len(guid) == 16 and guid[14] == ord("h")
            transport = path_transport(path)
            if not is_hidapi:
                reason: str | None = "non_hidapi_driver"
            elif not (joystick.get_numhats() == 0 and joystick.get_numbuttons() == 16 and joystick.get_numaxes() == 6):
                reason = "capability_mismatch"
            elif transport is None:
                reason = "unsupported_path"
            elif transport == "bluetooth" and not allow_bluetooth:
                reason = "bluetooth_disabled"
            elif serial_key(serial) is None:
                reason = "missing_serial"
            elif selected is not None and serial_key(serial) != selected:
                reason = "serial_mismatch"
            else:
                reason = None
            return instance, serial, path_bytes, transport, reason

        def discover() -> list[tuple[int, str, bytes, TransportKind | None, bool]]:
            sdl.SDL_JoystickUpdate()
            devices: list[tuple[int, str, bytes, TransportKind | None, bool]] = []
            for index in range(pygame.joystick.get_count()):
                vendor = int(sdl.SDL_JoystickGetDeviceVendor(index))
                product = int(sdl.SDL_JoystickGetDeviceProduct(index))
                instance = int(sdl.SDL_JoystickGetDeviceInstanceID(index))
                if vendor != SONY or product not in DUALSHOCK_4:
                    last_reasons[instance] = "unsupported_vid_pid"
                    continue
                joystick = joysticks.get(instance)
                if joystick is None:
                    joystick = pygame.joystick.Joystick(index)
                    if joystick.get_instance_id() != instance:
                        raise OSError("The controller changed during enumeration.")
                    joysticks[instance] = joystick
                inst, serial, path_bytes, transport, reason = evaluate_joystick(index, joystick)
                last_reasons[inst] = reason
                devices.append((inst, serial, path_bytes, transport, reason is None))
            return devices

        def poll() -> tuple[DeviceState, ...]:
            nonlocal last_enum_error
            # Read already-verified handles before SDL can announce a device removal.
            drained = {instance: read_reports(raw) for instance, (_, _, _, raw) in handles.items()}
            diag_state: dict[int, str] = {}
            try:
                found = discover()
                last_enum_error = None
            except (OSError, pygame.error) as exc:
                # The valid prefix can still deliver Circle. Enumeration cannot authorize motion.
                err_key = f"{type(exc).__name__}:{exc}"
                if last_enum_error != err_key:
                    last_enum_error = err_key
                    LOGGER.warning("Controller enumeration error: %s", exc)
                found = []
            present = {instance for instance, _, _, _, _ in found}
            supported = {
                (instance, serial, path_bytes, transport)
                for instance, serial, path_bytes, transport, valid in found if valid and transport is not None
            }
            devices: list[DeviceState] = []
            for instance, (serial, path_bytes, transport, raw) in tuple(handles.items()):
                prefix, complete = drained[instance]
                if (instance, serial, path_bytes, transport) not in supported:
                    if complete:
                        # A pending read may have completed during the SDL removal check.
                        tail, _ = read_reports(raw, MAX_REPORTS - len(prefix))
                        prefix += tail
                    if prefix:
                        path = path_bytes.decode("utf-8", errors="replace")
                        devices.append(DeviceState(instance, serial, path, prefix, False, transport))
                    del drained[instance]
                elif complete:
                    continue
                else:
                    last_reasons[instance] = "drain_saturated"
                sdl.SDL_hid_close(raw)
                del handles[instance]

            for instance, serial, path_bytes, found_transport, valid in found:
                reports: tuple[bytes, ...] | None = None
                complete = False
                if valid and found_transport is not None:
                    if instance in drained:
                        reports, complete = drained[instance]
                        if complete:
                            diag_state[instance] = f"ready:{found_transport}:{serial}"
                        else:
                            last_reasons[instance] = "drain_saturated"
                            diag_state[instance] = "drain_saturated"
                    elif (opened := open_verified_handle(instance, serial, path_bytes, found_transport)) is not None:
                        reports, complete = read_reports(opened, INITIAL_FLUSH_LIMIT)
                        if complete:
                            if len(reports) > MAX_REPORTS:
                                reports = reports[-MAX_REPORTS:]
                            handles[instance] = serial, path_bytes, found_transport, opened
                            diag_state[instance] = f"ready:{found_transport}:{serial}"
                        else:
                            sdl.SDL_hid_close(opened)
                            reports = None
                            last_reasons[instance] = "drain_saturated"
                            diag_state[instance] = "drain_saturated"
                    else:
                        diag_state[instance] = last_reasons.get(instance) or "hid_open_failed"
                elif (reason := last_reasons.get(instance)) is not None:
                    diag_state[instance] = reason
                path = path_bytes.decode("utf-8", errors="replace")
                devices.append(DeviceState(instance, serial, path, reports, complete, found_transport or "usb"))
            log_diag(diag_state)
            for removed in joysticks.keys() - present:
                joysticks.pop(removed).quit()
                last_reasons.pop(removed, None)
            return tuple(devices)

        def inspect_all(states: dict[int, DeviceState]) -> list[dict[str, Any]]:
            sdl.SDL_JoystickUpdate()
            entries: list[dict[str, Any]] = []
            for index in range(pygame.joystick.get_count()):
                vendor = int(sdl.SDL_JoystickGetDeviceVendor(index))
                product = int(sdl.SDL_JoystickGetDeviceProduct(index))
                instance = int(sdl.SDL_JoystickGetDeviceInstanceID(index))
                joystick = joysticks.get(instance)
                temp_joystick = None
                if joystick is None:
                    try:
                        temp_joystick = pygame.joystick.Joystick(index)
                        joystick = temp_joystick
                    except pygame.error:
                        joystick = None
                try:
                    name = joystick.get_name() if joystick is not None else "<unavailable>"
                    guid_hex = joystick.get_guid() if joystick is not None else ""
                    guid = bytes.fromhex(guid_hex) if guid_hex else b""
                    is_hidapi = len(guid) == 16 and guid[14] == ord("h")
                    buttons = joystick.get_numbuttons() if joystick is not None else 0
                    axes = joystick.get_numaxes() if joystick is not None else 0
                    hats = joystick.get_numhats() if joystick is not None else 0
                    handle = sdl.SDL_JoystickFromInstanceID(instance)
                    serial = (
                        cast(bytes, sdl.SDL_JoystickGetSerial(handle) or b"").decode("ascii", errors="replace")
                        if handle else ""
                    )
                    path = (
                        cast(bytes, sdl.SDL_JoystickPath(handle) or b"").decode("utf-8", errors="replace")
                        if handle else ""
                    )
                finally:
                    if temp_joystick is not None:
                        temp_joystick.quit()
                transport = path_transport(path)
                state = states.get(instance)
                last_raw = state.reports[-1] if state and state.reports else None
                last_report = (
                    decode_ps4_report(last_raw, transport)
                    if last_raw is not None and transport is not None else None
                )
                reason = last_reasons.get(instance)
                if reason is None and (vendor != SONY or product not in DUALSHOCK_4):
                    reason = "unsupported_vid_pid"
                if reason is None and last_raw is not None and last_report is None:
                    # Reports arrived but none decode: surface it instead of looking healthy.
                    reason = "report_decode_failed"
                entries.append({
                    "index": index,
                    "instance": instance,
                    "name": name,
                    "vid": f"0x{vendor:04x}",
                    "pid": f"0x{product:04x}",
                    "transport": transport or "unknown",
                    "hidapi": is_hidapi,
                    "buttons": buttons,
                    "axes": axes,
                    "hats": hats,
                    "serial": serial,
                    "path": path,
                    "last_report": last_report,
                    "last_report_length": len(last_raw) if last_raw is not None else None,
                    "last_report_id": f"0x{last_raw[0]:02x}" if last_raw else None,
                    "rejection_reason": reason,
                })
            return entries

        yield poll, inspect_all
    finally:
        for _, _, _, raw in handles.values():
            sdl.SDL_hid_close(raw)
        pygame.joystick.quit()


@contextmanager
def open_windows_controller(selected_serial: str | None = None, *, allow_bluetooth: bool = False) -> Iterator[Poll]:
    with _controller_session(selected_serial, allow_bluetooth=allow_bluetooth) as (poll, _inspect):
        yield poll


def diagnose_windows_controllers(
    selected_serial: str | None = None, *, allow_bluetooth: bool = True,
) -> list[dict[str, Any]]:
    with _controller_session(selected_serial, allow_bluetooth=allow_bluetooth) as (poll, inspect_all):
        states = {device.instance: device for device in poll()}
        Event().wait(0.10)
        for device in poll():
            if device.reports or device.instance not in states:
                states[device.instance] = device
        return inspect_all(states)


def _print_diagnostics() -> None:
    entries = diagnose_windows_controllers(allow_bluetooth=True)
    if not entries:
        print("[]")
        print(
            "No SDL-visible controllers found. Check USB data cable (avoid charge-only cables), "
            "Windows Bluetooth pairing, or close DS4Windows/Steam Input if hiding the DualShock 4."
        )
        return
    for entry in entries:
        print(entry)
    if any(entry["rejection_reason"] == "report_decode_failed" for entry in entries):
        print(
            "report_decode_failed: HID reports arrived but none decoded as a DualShock 4 state report. "
            f"Expected USB {USB_REPORT_SIZE} bytes with ID 0x01, or Bluetooth {BT_REPORT_SIZE}/{BT_HID_REPORT_SIZE} "
            "bytes with ID 0x11-0x14 and the 0x80 HID flag; see last_report_length and last_report_id."
        )
    if any(entry["rejection_reason"] is not None for entry in entries):
        print(
            "Troubleshooting: use a data-capable USB cable or Windows Bluetooth pairing for Sony DualShock 4 "
            "(VID 0x054C, PID 0x05C4/0x09CC), and close DS4Windows or Steam Input if they emulate Xbox/non-HIDAPI devices."
        )


if __name__ == "__main__":
    _print_diagnostics()
