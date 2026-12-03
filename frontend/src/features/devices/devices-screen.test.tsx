// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { useEligibleSearchSetup, useRefreshRuntime, useRuntime, useRuntimeView } from "@/features/runtime";
import type { Component, FrontendProfile, Proximity, Snapshot } from "@/generated/api-v1";
import { DevicesScreen } from "./devices-screen";

vi.mock("@/features/runtime", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/features/runtime")>(),
  useRuntimeView: vi.fn(),
  useRuntime: vi.fn(),
  useRefreshRuntime: vi.fn(),
  useEligibleSearchSetup: vi.fn(),
}));

afterEach(cleanup);

const time = 1_800_000_000_000;

function makeProfile(profileId: string): FrontendProfile {
  return {
    profile_id: profileId,
    protocol_version: 1,
    evidence_kind: "Fixture",
    max_header_bytes: 2048,
    max_frame_bytes: 131072,
    max_frame_width: 640,
    max_frame_height: 480,
    max_frame_pixels: 307200,
    max_event_message_bytes: 262144,
    max_client_message_bytes: 4096,
    heartbeat_interval_ms: 100,
    heartbeat_deadline_ms: 350,
    display_deadline_ms: 600,
    capture_age_limit_ms: 750,
  };
}

const ready = (component: Component["component"]): Component => ({ component, status: "Ready", cause_codes: [] });

function makeSnapshot(profile: FrontendProfile, proximity: Proximity): Snapshot {
  return {
    protocol_version: 1,
    backend_boot_id: "boot",
    event_seq: 1,
    qualification_profile_id: profile.profile_id,
    qualification_profile: profile,
    active_session: null,
    active_object: null,
    runtime: { effective_session_state: null, motion_permission: "Disarmed", control_generation: 1, persistence_pending: false },
    readiness: {
      components: [
        ready("Backend"), ready("Storage"), ready("Command"), ready("RobotVideo"), ready("DisplayedRobotVideo"),
        ready("Webcam"), ready("Controller"), ready("AI"), ready("Workspace"), ready("QualificationProfile"),
      ],
      can_resume: false,
      can_start: { Gestures: false, Controller: false },
    },
    failures: [],
    pending_candidate: null,
    operations: [],
    lease: { state: "Unowned", owner_client_id: null, control_generation: 1, can_acquire: true },
    proximity,
    retention: {
      settings: { retention_days: 7, revision: 1, updated_at_ms: time },
      deletion: { status: "Complete", remaining_objects: 0, remaining_files: 0, error_code: null },
      active_object_expires_at_ms: null,
      active_object_grace: false,
    },
  };
}

function setupView(profile: FrontendProfile, proximity: Proximity) {
  const snapshot = makeSnapshot(profile, proximity);
  vi.mocked(useRuntimeView).mockReturnValue({
    loading: false,
    recordsMode: true,
    connected: true,
    profile,
    health: {
      backend_boot_id: "boot",
      process_status: "Healthy",
      initialization: "Ready",
      storage_integrity: "Healthy",
      active_session_state: null,
      operational_state: "Idle",
      readiness: snapshot.readiness,
    },
    snapshot,
  });
  vi.mocked(useRuntime).mockReturnValue(null);
  vi.mocked(useRefreshRuntime).mockReturnValue(vi.fn());
  vi.mocked(useEligibleSearchSetup).mockReturnValue({ context: undefined, checking: false });
}

test("ble-terminal-v1 displays live proximity labeling and distance in mm on Devices", () => {
  setupView(makeProfile("ble-terminal-v1"), {
    state: "Warning",
    warning_latched: true,
    distance_mm: 150,
    sample_seq: 1,
    source_epoch: "ble-terminal-1",
    observed_at_ms: time,
  });

  render(<DevicesScreen />);
  expect(screen.getByRole("heading", { name: "Proximity sensor" })).toBeTruthy();
  expect(screen.queryByRole("heading", { name: "Simulated proximity" })).toBeNull();
  expect(screen.getByText("Distance 150 mm")).toBeTruthy();
  expect(screen.getByText("The sensor reported a nearby obstacle.")).toBeTruthy();
});

test("pure simulation profiles preserve Simulated proximity labeling on Devices", () => {
  setupView(makeProfile("fixture-review-v1"), {
    state: "Unknown",
    warning_latched: false,
    distance_mm: null,
    sample_seq: null,
    source_epoch: null,
    observed_at_ms: null,
  });

  render(<DevicesScreen />);
  expect(screen.getByRole("heading", { name: "Simulated proximity" })).toBeTruthy();
  expect(screen.getByText("No valid current simulated reading.")).toBeTruthy();
  expect(screen.getByText("Simulated robot video")).toBeTruthy();
});

test("ble-terminal-camera-v1 shows ESP32-CAM robot camera and workspace-only readiness guidance on Devices", () => {
  const profile = makeProfile("ble-terminal-camera-v1");
  const snapshot = makeSnapshot(profile, {
    state: "Clear",
    warning_latched: false,
    distance_mm: 450,
    sample_seq: 3,
    source_epoch: "ble-terminal-1",
    observed_at_ms: time,
  });
  snapshot.readiness.components = [
    ready("Backend"), ready("Storage"), ready("Command"), ready("RobotVideo"),
    { component: "DisplayedRobotVideo", status: "Unavailable", cause_codes: ["NOT_READY"] },
    ready("Webcam"), ready("Controller"), ready("AI"),
    { component: "Workspace", status: "Unavailable", cause_codes: ["NOT_READY"] },
    ready("QualificationProfile"),
  ];
  vi.mocked(useRuntimeView).mockReturnValue({
    loading: false,
    recordsMode: true,
    connected: true,
    profile,
    health: {
      backend_boot_id: "boot",
      process_status: "Healthy",
      initialization: "Ready",
      storage_integrity: "Healthy",
      active_session_state: null,
      operational_state: "Idle",
      readiness: snapshot.readiness,
    },
    snapshot,
  });
  vi.mocked(useRuntime).mockReturnValue(null);
  vi.mocked(useRefreshRuntime).mockReturnValue(vi.fn());
  vi.mocked(useEligibleSearchSetup).mockReturnValue({ context: undefined, checking: false });

  render(<DevicesScreen />);
  expect(screen.getByText(/Live ESP32-CAM HTTP video \(unqualified\)/)).toBeTruthy();
  expect(screen.getByText("ESP32-CAM robot camera")).toBeTruthy();
  expect(screen.getByText(/Hardware paths are Ready/)).toBeTruthy();
  expect(screen.getByText(/workspace-scoped checks that turn Ready after opening Search Setup/)).toBeTruthy();
});

test("ble-terminal-v1 preserves Recorded robot video label on Devices", () => {
  setupView(makeProfile("ble-terminal-v1"), {
    state: "Unknown",
    warning_latched: false,
    distance_mm: null,
    sample_seq: null,
    source_epoch: null,
    observed_at_ms: null,
  });

  render(<DevicesScreen />);
  expect(screen.getByText(/Unqualified direct F\/B\/L\/R\/S commands/)).toBeTruthy();
  expect(screen.getByText("Recorded robot video")).toBeTruthy();
});

test("ble-terminal profiles show DualShock 4 USB/Bluetooth guidance while preserving local-controller-v1 copy", () => {
  const unknownProximity: Proximity = {
    state: "Unknown",
    warning_latched: false,
    distance_mm: null,
    sample_seq: null,
    source_epoch: null,
    observed_at_ms: null,
  };

  for (const profileId of ["ble-terminal-v1", "ble-terminal-camera-v1"]) {
    setupView(makeProfile(profileId), unknownProximity);
    render(<DevicesScreen />);
    fireEvent.change(screen.getByLabelText("Readiness mode"), { target: { value: "Controller" } });
    expect(
      screen.getByText(
        "Connect one Sony DualShock 4 by USB data cable or Windows Bluetooth (or set LAF_CONTROLLER_SERIAL). Close DS4Windows or Steam Input if they hide the controller.",
      ),
    ).toBeTruthy();
    cleanup();
  }

  setupView(makeProfile("local-controller-v1"), unknownProximity);
  render(<DevicesScreen />);
  fireEvent.change(screen.getByLabelText("Readiness mode"), { target: { value: "Controller" } });
  expect(
    screen.getByText("Connect the configured DualShock 4 by USB and check that Windows recognizes it."),
  ).toBeTruthy();
});
