import type { FrontendProfile } from "@/generated/api-v1";

export const LOCAL_YOLOE_PROFILE = "local-yoloe-v1";
export const LOCAL_GESTURES_PROFILE = "local-gestures-v1";
export const LOCAL_CONTROLLER_PROFILE = "local-controller-v1";
export const PHASE_06_PROFILE = "phase-06-v1";
export const BLE_TERMINAL_PROFILE = "ble-terminal-v1";
export const BLE_TERMINAL_CAMERA_PROFILE = "ble-terminal-camera-v1";

export function localSearchPaths(profile?: FrontendProfile) {
  const profileId = profile?.evidence_kind === "Fixture" ? profile.profile_id : undefined;
  const integrated = profileId === PHASE_06_PROFILE;
  const bleTerminalCamera = profileId === BLE_TERMINAL_CAMERA_PROFILE;
  const bleTerminal = profileId === BLE_TERMINAL_PROFILE || bleTerminalCamera;
  const localGestures = integrated || bleTerminal || profileId === LOCAL_GESTURES_PROFILE;
  const localController = integrated || bleTerminal || profileId === LOCAL_CONTROLLER_PROFILE;
  return {
    integrated,
    bleTerminal,
    bleTerminalCamera,
    localMatching: integrated || bleTerminal || profileId === LOCAL_YOLOE_PROFILE,
    localGestures,
    localController,
    simulatedGestures: !!profileId && !localGestures,
    simulatedController: !!profileId && !localController,
    simulatedProximity: !!profileId && !bleTerminal,
  };
}

export function isFixtureMode() {
  return process.env.LAF_MODE === "fixture";
}

export function fixtureHarnessEnabled() {
  return isFixtureMode() && process.env.LAF_FIXTURE_HARNESS === "1";
}

export function readConfig() {
  const rawPort = process.env.LAF_BACKEND_PORT ?? "8000";
  const port = Number(rawPort);
  if (!/^\d{1,5}$/.test(rawPort) || port < 1 || port > 65535) {
    throw new Error("LAF_BACKEND_PORT must be an integer from 1 to 65535.");
  }
  return {
    fixtureEnabled: isFixtureMode(),
    recordsEnabled: (process.env.LAF_MODE || "records") === "records",
    backendBaseUrl: `http://127.0.0.1:${port}/api/v1`,
  };
}
