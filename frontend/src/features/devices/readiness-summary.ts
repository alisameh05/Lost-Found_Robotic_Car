import type { RuntimeView } from "@/features/runtime";
import type { Component, ComponentName, ControlMode, Readiness } from "@/generated/api-v1";

export const modeLabels = { Gestures: "Gestures", Controller: "Controller (PS4)" } satisfies Record<ControlMode, string>;

export function describeDeviceReadiness(readiness: Readiness | undefined, mode: ControlMode) {
  const selectedInput = mode === "Gestures" ? "Webcam" : "Controller";
  const inactiveInput = mode === "Gestures" ? "Controller" : "Webcam";
  const shared = readiness?.components.filter(({ component }) => component !== selectedInput && component !== inactiveInput) ?? [];
  const selected = readiness?.components.find(({ component }) => component === selectedInput);
  const inactive = readiness?.components.find(({ component }) => component === inactiveInput);
  const required = selected ? [...shared, selected] : shared;
  const unavailable = required.filter(({ status }) => status === "Unavailable").map(({ component }) => component);
  const status = unavailable.length > 0 ? "Unavailable" : required.some(({ status }) => status === "Initializing") ? "Initializing"
    : shared.length === 8 && selected ? "Ready" : "Unknown";
  return { status, shared, selected, inactive, unavailable };
}

export type DeviceReadinessSummary = ReturnType<typeof describeDeviceReadiness> & {
  /** Workspace-scoped checks that are only waiting for Search Setup to acquire control. */
  awaitingSetup?: readonly ComponentName[];
};

/** Checks the backend reports Ready only inside a Search Setup or Live Search that owns control. */
export const workspaceScopedComponents: ReadonlySet<ComponentName> = new Set(["DisplayedRobotVideo", "Workspace"]);

function awaitsControl({ component, status, cause_codes }: Component) {
  return workspaceScopedComponents.has(component) && status === "Unavailable"
    && cause_codes.length > 0 && cause_codes.every((code) => code === "NOT_READY");
}

/**
 * Presentation only: with no active search, an unowned workspace check is expected to be Unavailable.
 * It is reported as awaiting setup only while every other required path is Ready. Backend gates are unchanged.
 */
export function awaitingWorkspaceSetup(
  summary: ReturnType<typeof describeDeviceReadiness>, activeSearch: boolean,
): ComponentName[] {
  if (activeSearch || !summary.selected || summary.shared.length !== 8) return [];
  const required = [...summary.shared, summary.selected];
  const awaiting = required.filter(awaitsControl);
  return awaiting.length > 0 && required.every((observation) => awaiting.includes(observation) || observation.status === "Ready")
    ? awaiting.map(({ component }) => component) : [];
}

/** Summarize component observations for one mode. Start and Resume have separate eligibility gates. */
export function summarizeDeviceReadiness(readiness: Readiness | undefined, mode: ControlMode) {
  const { status, unavailable } = describeDeviceReadiness(readiness, mode);
  return { status, unavailable };
}

export function deviceReadinessView(view: RuntimeView, inspectedMode: ControlMode = "Gestures") {
  const snapshot = view.failedRead ? undefined : view.snapshot;
  const session = snapshot?.active_session;
  const active = session?.state === "Searching" || session?.state === "Paused" ? session : undefined;
  const activeModeUnavailable = !snapshot && !!view.health?.active_session_state;
  const mode = active?.control_mode ?? inspectedMode;
  const readiness = snapshot?.readiness ?? view.health?.readiness;
  const described = describeDeviceReadiness(activeModeUnavailable ? undefined : readiness, mode);
  const summary: DeviceReadinessSummary = {
    ...described, awaitingSetup: awaitingWorkspaceSetup(described, !!active || activeModeUnavailable),
  };
  return { snapshot, active, activeModeUnavailable, mode, readiness, summary };
}
