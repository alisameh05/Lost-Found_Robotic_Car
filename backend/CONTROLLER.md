# Windows DualShock 4 input

`local-controller-v1` uses a selected USB DualShock 4. Robot video, logical command output, AI readiness and Gestures use fixtures. Run this profile in records mode with an eligible saved Lost object.

## Select the device

Install the hash-locked Windows x64 Python 3.11 runtime using `./experiments/vision/setup.ps1`. The lock pins Pygame 2.6.1, and the adapter also requires its SDL 2.28.4 runtime. See the [locked dependencies](../experiments/vision/requirements.lock) and [notices](../experiments/vision/NOTICES.md).

Connect the selected controller with a USB data cable (or pair it via Windows Bluetooth for `ble_terminal` mode) and run the diagnostic command below. Each SDL-visible entry lists the SDL index and instance, device name, VID/PID, transport (`usb` or `bluetooth`), HIDAPI driver status, button/axis/hat counts, serial, Windows HID path, last decoded report's tick and normalized input, and any rejection reason (for example `non_hidapi_driver`, `unsupported_vid_pid`, `unsupported_path`, `bluetooth_disabled`, `missing_serial`, `capability_mismatch`, `feature_report_mismatch`, or `drain_saturated`). Release the D-pad and Circle before starting. For `local-controller-v1` or `device` mode, copy the selected USB unit's serial to private local configuration; in `ble_terminal` mode (`./launch.ps1 -BluetoothTerminal`), a single Sony DualShock 4 over USB or Bluetooth is auto-selected when `LAF_CONTROLLER_SERIAL` / `-ControllerSerial` is unset.

```powershell
$visionPython = (Resolve-Path '.local-runtime/venv/Scripts/python.exe').Path
& $visionPython -m backend.app.controller
$env:LAF_SIMULATION_PROFILE = 'local-controller-v1'
$env:LAF_CONTROLLER_SERIAL = '<serial from the selected USB controller>'
& $visionPython -m backend.app
```

For `local-controller-v1` and `device` mode, the adapter checks Sony VID `054C`, PID `05C4` or `09CC`, a matching serial and the Windows USB HID path, and verifies the serial using USB feature report `0x12`. In `ble_terminal` mode, it also accepts Windows Bluetooth HID DualShock 4 paths with `SDL_JOYSTICK_HIDAPI_PS4_RUMBLE=1`, decoding 78-byte extended `0x11`–`0x14` reports and verifying the raw handle serial via `SDL_hid_get_serial_number_string`. Both transports require the SDL HIDAPI profile with 16 digital buttons, six axes and no hats. A second unit with another serial cannot take over during an active session, and duplicate/ambiguous controllers make the path unavailable.

## Windows troubleshooting

- **No controller listed or only charge-only power:** Many micro-USB cables carry power wires only without USB data lines; switch to a known USB data cable or pair the DualShock 4 over Windows Bluetooth (`Share + PS` until the lightbar double-flashes, then add `Wireless Controller` in Windows Bluetooth settings).
- **`unsupported_vid_pid` / `non_hidapi_driver` / missing `054C`:** Tools such as DS4Windows, Steam Input, or HidHide can hide the raw Sony HIDAPI device or emulate an Xbox 360 controller (`045E:028E`). Close DS4Windows and disable Steam PlayStation Controller Support before launching.
- **Spurious dropouts under AI/CPU load:** The adapter flushes up to 512 stale pre-open HID reports on initial open and drains up to 256 reports per 15 ms poll; if `drain_saturated` persists, reconnect the controller or switch from a congested hub to a direct port.

## Mapping and recovery

The pinned SDL 2.28.4 HIDAPI PS4 driver documents the USB report format. The D-pad hat values `0`, `4`, `6` and `2` mean Up, Down, Left and Right. Those directions yield forward, backward, left and right while held. Hat value `8` is a clean release. Diagonal hat values stop without establishing neutral. The Circle bit overrides the D-pad and invokes Emergency Stop. [SDL PS4 input decoder](https://github.com/libsdl-org/SDL/blob/release-2.28.4/src/joystick/hidapi/SDL_hidapi_ps4.c)

The worker updates SDL and drains a bounded batch of USB reports every 15 ms with background joystick input enabled. It requires a valid 64-byte USB state report with an advancing device tick to refresh input. It preserves stop and Circle transitions when later reports arrive in the same batch. A fresh Circle report retains stop-only authority in the same session if a disconnect or control change occurs before processing. Movement samples expire after 180 ms and carry a connection generation and coordinator scope. The browser still needs a current controlling lease, a focused and usable workspace, and fresh displayed video. Following controller loss, reconnect the selected unit, reacquire control, acknowledge the failure, choose Resume, release the D-pad, then hold a direction. Circle release leaves Emergency Stop recovery in place. The UI Emergency Stop remains available in either mode.

## Verification

The selected controller was discovered on Windows 11 26H2 (build 26300.9974) using Pygame 2.6.1 and SDL 2.28.4. It connected directly over USB as Sony `054C:09CC`, interface `03`, and exposed the expected HIDAPI capabilities. The joystick serial matched the serial read from the raw input handle. SDL assigned instance `0` during discovery and instance `1` when the coordinator opened the unit again in the same process. The serial stays in private local configuration.

The selected controller produced advancing 64-byte USB reports with ID `0x01`. A released D-pad produced hat value `8`. Pressing and releasing Circle set and cleared bit `0x40` in the button byte. Hands-on qualification still needs all four held directions and release, a diagonal, Circle while a direction is held, disconnect and reconnect, and changes in logical permission on focus loss. Timing from an observed report or removal to logical STOP remains to be measured.

The deterministic tests use synthetic USB reports through the device polling boundary and the actual coordinator, protected records service and simulated command device. They cover the four directions, release, conflicts, ambiguous identity, a second device, removal, a stalled poll, replayed report ticks, held input across recovery, browser focus and Circle during Pause, blocked inference and a blocked writer. The timeout bounds the age of a report using the previous poll's monotonic timestamp.
