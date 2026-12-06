from contextlib import nullcontext
from dataclasses import replace
from queue import Empty, Queue
from threading import Event
from time import monotonic, perf_counter_ns, sleep
from types import SimpleNamespace
from unittest.mock import Mock

from backend.app import controller as native
from backend.app.controller import Controller, DeviceState
from backend.app.motion import InputScope

SERIAL = "12-34-56-78-9a-bc"
PATH = r"\\?\hid#vid_054c&pid_09cc#sample#{4d1e55b2-f16f-11cf-88cb-001111000030}"
BT_PATH = r"\\?\hid#{00001124-0000-1000-8000-00805f9b34fb}_vid&0002054c_pid&09cc#8&1234abcd&0&0000#{4d1e55b2-f16f-11cf-88cb-001111000030}"


def bt_report(
    *buttons: int, report_id: int = 0x11, hid_present: bool = True, disconnected: bool = False,
    tick: int = 100, size: int = 78,
) -> bytes:
    hats = {frozenset(): 8, frozenset((11,)): 0, frozenset((12,)): 4, frozenset((13,)): 6,
            frozenset((14,)): 2, frozenset((11, 14)): 1}
    report = bytearray(size)
    report[0] = report_id
    report[1] = 0x80 if hid_present else 0x00
    report[7] = (hats[frozenset(buttons) & {11, 12, 13, 14}]
                 | (0x40 if 1 in buttons else 0) | (0x80 if 3 in buttons else 0))
    report[12:14] = (tick % 65536).to_bytes(2, "little")
    if disconnected:
        report[33] = 4
    return bytes(report)


def device(instance: int, *buttons: int, serial: str = SERIAL, path: str = PATH) -> DeviceState:
    hats = {frozenset(): 8, frozenset((11,)): 0, frozenset((12,)): 4, frozenset((13,)): 6,
            frozenset((14,)): 2, frozenset((11, 14)): 1}
    report = bytearray(64)
    report[0] = 1
    report[5] = (hats[frozenset(buttons) & {11, 12, 13, 14}]
                 | (0x40 if 1 in buttons else 0) | (0x80 if 3 in buttons else 0))
    return DeviceState(instance, serial, path, (bytes(report),))


def bt_device(
    instance: int, *buttons: int, serial: str = SERIAL, path: str = BT_PATH,
    report_id: int = 0x11, hid_present: bool = True, disconnected: bool = False,
) -> DeviceState:
    return DeviceState(
        instance, serial, path,
        (bt_report(*buttons, report_id=report_id, hid_present=hid_present, disconnected=disconnected),),
        transport="bluetooth",
    )


def fresh_reports(devices: list[DeviceState]) -> tuple[DeviceState, ...]:
    tick = (perf_counter_ns() * 3 // 16000) % 65536
    result: list[DeviceState] = []
    for device_state in devices:
        if device_state.reports is None:
            result.append(device_state)
            continue
        transport = native.path_transport(device_state.path) or device_state.transport
        updated: list[bytes] = []
        for index, report in enumerate(device_state.reports):
            t_bytes = ((tick + index) % 65536).to_bytes(2, "little")
            if transport == "bluetooth" and len(report) in native.BT_REPORT_SIZES:
                updated.append(report[:12] + t_bytes + report[14:])
            else:
                updated.append(report[:10] + t_bytes + report[12:])
        result.append(replace(device_state, reports=tuple(updated)))
    return tuple(result)


def test_selected_usb_device_supplies_fresh_scoped_digital_input() -> None:
    devices = [device(1), device(2, 14, serial="01-23-45-67-89-ab")]
    controller = Controller(SERIAL, 0.18, lambda: nullcontext(lambda: fresh_reports(devices)))
    scope = InputScope("boot", "session", 1)

    def expect(intent: str | None) -> None:
        until = monotonic() + 2
        while monotonic() < until:
            observation = controller.observe(scope)
            if intent is None and observation.at is None:
                return
            if observation.sample and observation.sample.intent == intent:
                assert observation.sample.scope == scope
                return
            sleep(0.005)
        raise AssertionError((intent, observation))

    controller.start()
    try:
        expect("neutral")
        for button, intent in [(11, "forward"), (12, "backward"), (13, "left"), (14, "right")]:
            devices[0] = device(1, button)
            expect(intent)
        devices[0] = device(1, 11, 14)
        expect("invalid")
        devices[0] = device(1, 11, 14, 1)
        expect("emergency")
        devices[0] = device(1, 3)
        expect("neutral")
        devices.append(device(3, 11))
        expect(None)
        devices[:] = [device(2, 14, serial="01-23-45-67-89-ab")]
        expect(None)
    finally:
        controller.close()


def test_report_batches_preserve_conflict_release_and_circle_before_removal() -> None:
    queue: Queue[tuple[DeviceState, ...]] = Queue()
    received = Event()
    scope = InputScope("boot", "session", 1)

    def poll() -> tuple[DeviceState, ...]:
        received.set()
        try:
            return queue.get(timeout=0.04)
        except Empty:
            return (replace(device(1), reports=()),)

    controller = Controller(SERIAL, 0.5, lambda: nullcontext(poll))

    def send(states: tuple[DeviceState, ...]) -> None:
        received.clear()
        queue.put(states)
        # Reentry into the device poll proves the preceding batch was published.
        assert received.wait(1)

    def batch(*held: tuple[int, ...]) -> tuple[DeviceState, ...]:
        combined = tuple(report for buttons in held for report in (device(1, *buttons).reports or ()))
        return fresh_reports([replace(device(1), reports=combined)])

    def expect(intent: str) -> None:
        observation = controller.observe(scope)
        assert observation.sample and observation.sample.intent == intent

    controller.observe(scope)
    controller.start()
    try:
        assert received.wait(1)
        send(batch((11,), (11, 3)))
        expect("forward")  # Up has a zero button byte and is still a held direction.
        send(batch((), (11, 14), (11,)))
        expect("invalid")
        send(batch((), (11,)))
        expect("neutral")
        send(batch((11, 1), (11,)))
        send(())
        stopped = controller.observe(scope)
        assert stopped.at is None and stopped.sample and stopped.sample.intent == "emergency"
        assert controller.observe(scope).sample is None
        send(batch((11,)))
        failed = batch((11, 1))
        send((replace(failed[0], complete=False),))
        send(())
        reconnected = batch((11,))
        send((replace(reconnected[0], instance=2),))
        expect("emergency")
        expect("forward")
    finally:
        controller.close()


def test_native_poll_verifies_the_raw_unit_and_preserves_circle_when_discovery_fails(monkeypatch) -> None:
    sdl = Mock()
    sdl.SDL_SetHintWithPriority.return_value = 1
    sdl.SDL_JoystickGetDeviceVendor.return_value = 0x054C
    sdl.SDL_JoystickGetDeviceProduct.return_value = 0x09CC
    sdl.SDL_JoystickGetDeviceInstanceID.return_value = 1
    sdl.SDL_JoystickFromInstanceID.return_value = 1
    sdl.SDL_JoystickGetAttached.return_value = 1
    sdl.SDL_JoystickGetSerial.return_value = SERIAL.encode()
    sdl.SDL_JoystickPath.return_value = PATH.encode()
    sdl.SDL_hid_open_path.return_value = 7
    feature_serial = "deadbeefcafe"
    pending: list[bytes] = []

    def read_identity(handle, data, size):
        assert handle == 7 and data[0] == 0x12
        data[1:7] = bytes.fromhex(feature_serial)[::-1]
        return 7

    def read_report(handle, data, size, timeout):
        if not pending:
            return 0
        report = pending.pop(0)
        data[:len(report)] = report
        return len(report)

    sdl.SDL_hid_get_feature_report.side_effect = read_identity
    sdl.SDL_hid_read_timeout.side_effect = read_report
    joystick = SimpleNamespace(get_instance_id=lambda: 1, get_guid=lambda: "00" * 14 + "6800",
                               get_numhats=lambda: 0, get_numbuttons=lambda: 16, get_numaxes=lambda: 6,
                               quit=lambda: None)
    get_count = Mock(return_value=1)
    pygame = SimpleNamespace(__file__="pygame/__init__.py", version=SimpleNamespace(ver=native.PYGAME_VERSION),
                             get_sdl_version=lambda: native.SDL_VERSION, error=RuntimeError,
                             joystick=SimpleNamespace(init=lambda: None, quit=lambda: None,
                                                      get_count=get_count, Joystick=lambda _: joystick))
    monkeypatch.setattr(native.sys, "platform", "win32")
    monkeypatch.setattr(native.ctypes, "CDLL", lambda _: sdl)
    monkeypatch.setattr(native, "import_module", lambda _: pygame)
    with native.open_windows_controller(SERIAL) as poll:
        assert poll()[0].reports is None
        sdl.SDL_hid_read_timeout.assert_not_called()
        sdl.SDL_hid_close.assert_called_once_with(7)

        feature_serial = SERIAL.replace("-", "")
        pending.extend(device(1).reports or ())
        assert poll()[0].reports == device(1).reports

        pending.extend(device(1, 1, 11).reports or ())
        get_count.side_effect = pygame.error("controller changed during enumeration")
        failed = poll()
        assert len(failed) == 1 and not failed[0].complete
        assert failed[0].reports == device(1, 1, 11).reports
        assert poll() == ()
        assert sdl.SDL_hid_open_path.call_count == 2


def test_path_transport_and_bluetooth_report_decoding() -> None:
    assert native.path_transport(PATH) == "usb"
    assert native.path_transport(r"\\?\hid#vid_054c&pid_05c4&mi_03#8&1234&0&0000#{4d1e55b2-f16f-11cf-88cb-001111000030}") == "usb"
    assert native.path_transport(BT_PATH) == "bluetooth"
    assert native.path_transport(r"\\?\hid#{00001124-0000-1000-8000-00805f9b34fb}_vid&0002054c_pid&05c4&col01#9&abc&0&0000#{4d1e55b2-f16f-11cf-88cb-001111000030}") == "bluetooth"
    assert native.path_transport(r"\\?\hid#vid_045e&pid_028e#sample#{4d1e55b2-f16f-11cf-88cb-001111000030}") is None

    usb_raw = device(1, 11).reports
    assert usb_raw is not None
    assert native.decode_ps4_report(usb_raw[0], "usb") == (0, "forward")
    assert native.decode_ps4_report(usb_raw[0], "bluetooth") is None

    assert native.BT_REPORT_SIZES == (78, 547)
    assert native.MAX_REPORT_SIZE + 1 == 548  # Non-truncating read buffer for Windows BTHHID reports.
    for size in native.BT_REPORT_SIZES:
        for report_id in (0x11, 0x12, 0x13, 0x14):
            assert native.decode_ps4_report(bt_report(report_id=report_id, tick=42, size=size), "bluetooth") == (42, "neutral")
        for button, intent in [(11, "forward"), (12, "backward"), (13, "left"), (14, "right")]:
            assert native.decode_ps4_report(bt_report(button, tick=99, size=size), "bluetooth") == (99, intent)
        assert native.decode_ps4_report(bt_report(11, 14, tick=101, size=size), "bluetooth") == (101, "invalid")
        assert native.decode_ps4_report(bt_report(11, 14, 1, tick=102, size=size), "bluetooth") == (102, "emergency")
        assert native.decode_ps4_report(bt_report(1, tick=104, size=size), "bluetooth") == (104, "emergency")
        assert native.decode_ps4_report(bt_report(3, tick=103, size=size), "bluetooth") == (103, "neutral")
        # The 16-bit hardware tick advances and wraps exactly as in 78-byte reports.
        assert native.decode_ps4_report(bt_report(tick=65535, size=size), "bluetooth") == (65535, "neutral")
        assert native.decode_ps4_report(bt_report(tick=65536, size=size), "bluetooth") == (0, "neutral")
        assert native.decode_ps4_report(bt_report(11, hid_present=False, size=size), "bluetooth") is None
        assert native.decode_ps4_report(bt_report(11, disconnected=True, size=size), "bluetooth") is None
        for report_id in (0x01, 0x10, 0x15):
            assert native.decode_ps4_report(bt_report(11, report_id=report_id, size=size), "bluetooth") is None
        assert native.decode_ps4_report(bt_report(11, size=size), "usb") is None
    for size in (64, 77, 79, 80, 546, 548):
        assert native.decode_ps4_report(bt_report(11, size=size), "bluetooth") is None
    assert native.decode_ps4_report(bt_report(11)[:64], "bluetooth") is None
    assert native.decode_ps4_report(bt_report(11), "usb") is None


def test_auto_select_supports_hot_plug_ambiguity_and_active_session_lock() -> None:
    devices: list[DeviceState] = []
    controller = Controller(
        None, 0.18, lambda: nullcontext(lambda: fresh_reports(devices)),
        auto_select=True, allow_bluetooth=True,
    )
    scope = InputScope("boot", "session", 1)

    def expect_ready(target_scope: InputScope | None, intent: str | None = None) -> native.ControllerObservation:
        until = monotonic() + 2
        last = controller.observe(target_scope)
        while monotonic() < until:
            last = controller.observe(target_scope)
            if intent is None and last.at is not None:
                return last
            if intent is not None and last.sample and last.sample.intent == intent:
                return last
            sleep(0.005)
        raise AssertionError((intent, last))

    def expect_unavailable(target_scope: InputScope | None) -> native.ControllerObservation:
        until = monotonic() + 2
        last = controller.observe(target_scope)
        while monotonic() < until:
            last = controller.observe(target_scope)
            if last.at is None:
                return last
            sleep(0.005)
        raise AssertionError(last)

    controller.start()
    try:
        # 0 controllers -> Unavailable.
        assert expect_unavailable(None).at is None

        # Hot-plug 1 USB controller -> Ready and emits D-pad / Circle intents.
        devices[:] = [device(1, 11, serial=SERIAL)]
        first_obs = expect_ready(scope, "forward")
        first_gen = first_obs.generation

        # Disconnect during active session -> Unavailable, then plug in a DIFFERENT serial while active -> stays Unavailable (no silent takeover).
        devices[:] = []
        expect_unavailable(scope)
        devices[:] = [device(2, 14, serial="01-23-45-67-89-ab")]
        sleep(0.08)
        assert controller.observe(scope).at is None

        # Original controller returns during active session -> Ready again.
        devices[:] = [device(1, 12, serial=SERIAL)]
        expect_ready(scope, "backward")

        # Two valid controllers simultaneously -> fails closed (Unavailable).
        devices.append(device(2, 14, serial="01-23-45-67-89-ab"))
        expect_unavailable(scope)

        # Idle (scope=None) with only the second controller present -> rebinds and increments generation.
        devices[:] = [device(2, serial="01-23-45-67-89-ab")]
        rebound = expect_ready(None)
        assert rebound.generation > first_gen
        devices[:] = [device(2, 14, serial="01-23-45-67-89-ab")]
        expect_ready(scope, "right")
    finally:
        controller.close()


def test_bluetooth_controller_requires_allow_bluetooth() -> None:
    devices = [bt_device(1, 11, serial=SERIAL)]
    scope = InputScope("boot", "session", 1)

    disallowed = Controller(
        SERIAL, 0.18, lambda: nullcontext(lambda: fresh_reports(devices)),
        allow_bluetooth=False,
    )
    disallowed.start()
    try:
        sleep(0.08)
        assert disallowed.observe(scope).at is None
    finally:
        disallowed.close()

    allowed = Controller(
        None, 0.18, lambda: nullcontext(lambda: fresh_reports(devices)),
        auto_select=True, allow_bluetooth=True,
    )
    allowed.start()
    try:
        until = monotonic() + 2
        obs = allowed.observe(scope)
        while monotonic() < until:
            obs = allowed.observe(scope)
            if obs.sample and obs.sample.intent == "forward":
                break
            sleep(0.005)
        assert obs.sample is not None and obs.sample.intent == "forward"
        devices[0] = bt_device(1, 11, 1, serial=SERIAL)
        until = monotonic() + 2
        while monotonic() < until:
            obs = allowed.observe(scope)
            if obs.sample and obs.sample.intent == "emergency":
                break
            sleep(0.005)
        assert obs.sample is not None and obs.sample.intent == "emergency"
    finally:
        allowed.close()


def _mock_sdl_env(monkeypatch, *, vendor=0x054C, product=0x09CC, serial=SERIAL, path=PATH,
                  guid="00" * 14 + "6800", hats=0, buttons=16, axes=6):
    sdl = Mock()
    sdl.SDL_SetHintWithPriority.return_value = 1
    sdl.SDL_JoystickGetDeviceVendor.return_value = vendor
    sdl.SDL_JoystickGetDeviceProduct.return_value = product
    sdl.SDL_JoystickGetDeviceInstanceID.return_value = 1
    sdl.SDL_JoystickFromInstanceID.return_value = 1
    sdl.SDL_JoystickGetAttached.return_value = 1
    sdl.SDL_JoystickGetSerial.return_value = serial.encode() if serial is not None else b""
    sdl.SDL_JoystickPath.return_value = path.encode()
    sdl.SDL_hid_open_path.return_value = 7
    joystick = SimpleNamespace(
        get_instance_id=lambda: 1, get_guid=lambda: guid, get_name=lambda: "Mock Controller",
        get_numhats=lambda: hats, get_numbuttons=lambda: buttons, get_numaxes=lambda: axes,
        quit=lambda: None,
    )
    get_count = Mock(return_value=1)
    pygame = SimpleNamespace(
        __file__="pygame/__init__.py", version=SimpleNamespace(ver=native.PYGAME_VERSION),
        get_sdl_version=lambda: native.SDL_VERSION, error=RuntimeError,
        joystick=SimpleNamespace(
            init=lambda: None, quit=lambda: None, get_count=get_count, Joystick=lambda _: joystick,
        ),
    )
    monkeypatch.setattr(native.sys, "platform", "win32")
    monkeypatch.setattr(native.ctypes, "CDLL", lambda _: sdl)
    monkeypatch.setattr(native, "import_module", lambda _: pygame)
    return sdl, get_count


def test_native_poll_flushes_initial_backlog_and_closes_on_runaway_stream(monkeypatch) -> None:
    sdl, _ = _mock_sdl_env(monkeypatch)
    pending: list[bytes] = []

    def read_identity(handle, data, size):
        if data[0] == 0x12:
            data[1:7] = bytes.fromhex(SERIAL.replace("-", ""))[::-1]
            return 7
        return 0

    def read_report(handle, data, size, timeout):
        if not pending:
            return 0
        report = pending.pop(0)
        assert size >= len(report)
        data[:len(report)] = report
        return len(report)

    sdl.SDL_hid_get_feature_report.side_effect = read_identity
    sdl.SDL_hid_read_timeout.side_effect = read_report

    with native.open_windows_controller(SERIAL) as poll:
        stale = (device(1).reports or ())[0]
        pending.extend([stale] * 120)
        first = poll()
        assert len(first) == 1 and first[0].complete is True
        assert len(first[0].reports or ()) == 120
        sdl.SDL_hid_close.assert_not_called()

        # Subsequent normal poll succeeds without re-opening.
        pending.extend(device(1, 11).reports or ())
        second = poll()
        assert len(second) == 1 and second[0].complete is True
        assert second[0].reports == device(1, 11).reports
        assert sdl.SDL_hid_open_path.call_count == 1

    # Exceeding INITIAL_FLUSH_LIMIT closes the runaway handle.
    sdl2, _ = _mock_sdl_env(monkeypatch)
    sdl2.SDL_hid_get_feature_report.side_effect = read_identity
    sdl2.SDL_hid_read_timeout.side_effect = lambda handle, data, size, timeout: 64
    with native.open_windows_controller(SERIAL) as poll2:
        runaway = poll2()
        assert len(runaway) == 1 and runaway[0].reports is None and runaway[0].complete is False
        sdl2.SDL_hid_close.assert_called_once_with(7)


def test_native_poll_supports_bluetooth_78_byte_reports_and_serial_verification(monkeypatch) -> None:
    sdl, _ = _mock_sdl_env(monkeypatch, path=BT_PATH)
    pending: list[bytes] = []
    bt_serial_ok = True

    def read_bt_serial(handle, buf, maxlen):
        assert handle == 7 and maxlen >= 16
        buf.value = SERIAL if bt_serial_ok else "deadbeefcafe"
        return 0

    def read_report(handle, data, size, timeout):
        assert size >= 78
        if not pending:
            return 0
        assert size >= len(pending[0])
        report = pending.pop(0)
        data[:len(report)] = report
        return len(report)

    sdl.SDL_hid_get_serial_number_string.side_effect = read_bt_serial
    sdl.SDL_hid_get_feature_report.return_value = 41
    sdl.SDL_hid_read_timeout.side_effect = read_report

    # Bluetooth disabled -> rejected without opening HID handle.
    with native.open_windows_controller(SERIAL, allow_bluetooth=False) as poll_disabled:
        disabled = poll_disabled()
        assert len(disabled) == 1 and disabled[0].reports is None
        sdl.SDL_hid_open_path.assert_not_called()

    # Bluetooth enabled -> sets PS4_RUMBLE hint, verifies serial, reads full 78-byte report.
    with native.open_windows_controller(None, allow_bluetooth=True) as poll:
        hint_calls = [(c.args[0], c.args[1], c.args[2]) for c in sdl.SDL_SetHintWithPriority.call_args_list]
        assert (b"SDL_JOYSTICK_HIDAPI", b"1", 2) in hint_calls
        assert (b"SDL_JOYSTICK_HIDAPI_PS4", b"1", 2) in hint_calls
        assert (b"SDL_JOYSTICK_HIDAPI_PS4_RUMBLE", b"1", 2) in hint_calls

        bt_serial_ok = False
        assert poll()[0].reports is None
        sdl.SDL_hid_close.assert_called_once_with(7)

        bt_serial_ok = True
        full_78 = bt_report(11, tick=321)
        pending.append(full_78)
        result = poll()
        assert len(result) == 1
        assert result[0].transport == "bluetooth"
        assert result[0].complete is True
        assert result[0].reports == (full_78,)

        # Windows BTHHID delivers zero-padded 547-byte reports: the buffer must hold them untruncated.
        padded = bt_report(13, tick=322, size=native.BT_HID_REPORT_SIZE)
        pending.append(padded)
        padded_result = poll()
        assert padded_result[0].complete is True
        assert padded_result[0].reports == (padded,)
        assert len(padded_result[0].reports[0]) == 547
        assert native.decode_ps4_report(padded_result[0].reports[0], "bluetooth") == (322, "left")
        assert all(call.args[2] == 548 for call in sdl.SDL_hid_read_timeout.call_args_list)


def test_diagnose_windows_controllers_reports_rejection_reasons_and_decoded_reports(monkeypatch) -> None:
    sdl, _ = _mock_sdl_env(monkeypatch, vendor=0x045E, product=0x028E, guid="00" * 16)
    closed = False

    def make_temp_joystick(_idx):
        nonlocal closed
        closed = False
        return SimpleNamespace(
            get_instance_id=lambda: 1, get_guid=lambda: "00" * 16, get_name=lambda: "Mock Xbox",
            get_numhats=lambda: 1, get_numbuttons=lambda: 10, get_numaxes=lambda: 6,
            quit=lambda: _set_closed(),
        )

    def _set_closed() -> None:
        nonlocal closed
        closed = True

    sdl.SDL_JoystickFromInstanceID.side_effect = lambda _inst: 0 if closed else 1
    pygame_mod = SimpleNamespace(
        __file__="pygame/__init__.py", version=SimpleNamespace(ver=native.PYGAME_VERSION),
        get_sdl_version=lambda: native.SDL_VERSION, error=RuntimeError,
        joystick=SimpleNamespace(
            init=lambda: None, quit=lambda: None, get_count=lambda: 1, Joystick=make_temp_joystick,
        ),
    )
    monkeypatch.setattr(native, "import_module", lambda _: pygame_mod)
    entries = native.diagnose_windows_controllers(allow_bluetooth=True)
    assert len(entries) == 1
    assert entries[0]["vid"] == "0x045e"
    assert entries[0]["pid"] == "0x028e"
    assert entries[0]["rejection_reason"] == "unsupported_vid_pid"
    assert entries[0]["hidapi"] is False
    assert entries[0]["path"] == PATH
    assert entries[0]["serial"] == SERIAL

    sdl2, _ = _mock_sdl_env(monkeypatch, path=BT_PATH)
    sdl2.SDL_hid_get_serial_number_string.side_effect = lambda h, b, m: (setattr(b, "value", SERIAL) or 0)
    sdl2.SDL_hid_get_feature_report.return_value = 41
    sample = bt_report(14, tick=77)
    reads = [sample, b""]

    def read_bt(handle, data, size, timeout):
        if not reads:
            return 0
        item = reads.pop(0)
        if not item:
            return 0
        data[:len(item)] = item
        return len(item)

    sdl2.SDL_hid_read_timeout.side_effect = read_bt
    bt_entries = native.diagnose_windows_controllers(allow_bluetooth=False)
    assert bt_entries[0]["transport"] == "bluetooth"
    assert bt_entries[0]["rejection_reason"] == "bluetooth_disabled"

    reads[:] = [sample, b""]
    bt_ok = native.diagnose_windows_controllers(allow_bluetooth=True)
    assert bt_ok[0]["transport"] == "bluetooth"
    assert bt_ok[0]["rejection_reason"] is None
    assert bt_ok[0]["last_report"] == (77, "right")
    assert bt_ok[0]["last_report_length"] == 78

    padded = bt_report(tick=78, size=native.BT_HID_REPORT_SIZE)
    reads[:] = [padded, b""]
    bt_padded = native.diagnose_windows_controllers(allow_bluetooth=True)
    assert bt_padded[0]["rejection_reason"] is None
    assert bt_padded[0]["last_report"] == (78, "neutral")
    assert bt_padded[0]["last_report_length"] == 547

    # Reports that arrive but cannot be decoded must not look healthy.
    undecodable = bt_report(tick=79, size=79)
    reads[:] = [undecodable, b""]
    bt_bad = native.diagnose_windows_controllers(allow_bluetooth=True)
    assert bt_bad[0]["last_report"] is None
    assert bt_bad[0]["rejection_reason"] == "report_decode_failed"
    assert bt_bad[0]["last_report_length"] == 79
    assert bt_bad[0]["last_report_id"] == "0x11"


def test_print_diagnostics_explains_report_decode_failures(monkeypatch, capsys) -> None:
    entry = {"rejection_reason": "report_decode_failed", "last_report_length": 79, "last_report_id": "0x11"}
    monkeypatch.setattr(native, "diagnose_windows_controllers", lambda **_: [entry])
    native._print_diagnostics()
    out = capsys.readouterr().out
    assert "report_decode_failed" in out and "78/547" in out
