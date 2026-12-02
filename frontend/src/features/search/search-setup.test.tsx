// @vitest-environment jsdom

import { cleanup, render, screen } from "@testing-library/react";
import { useEffect } from "react";
import { afterEach, expect, test, vi } from "vitest";
import { useObjectRecord, useRefreshRuntime, useRuntime, useRuntimeView } from "@/features/runtime";
import type { Component, FrontendProfile, Object as ObjectRecord, Proximity, Snapshot } from "@/generated/api-v1";
import { SearchSetupScreen } from "./search-setup";

vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: vi.fn() }) }));
vi.mock("@/features/objects", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/features/objects")>(),
  ReferenceImage: ({ onDisplay }: { onDisplay?: (available: boolean | undefined) => void }) => {
    useEffect(() => {
      onDisplay?.(true);
    }, [onDisplay]);
    return <div data-testid="reference-image" />;
  },
}));
vi.mock("@/features/runtime", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/features/runtime")>(),
  useRuntimeView: vi.fn(),
  useRuntime: vi.fn(),
  useRefreshRuntime: vi.fn(),
  useObjectRecord: vi.fn(),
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

const targetObject: ObjectRecord = {
  id: "obj-1",
  name: "Wallet",
  status: "Lost",
  registered_at_ms: time - 2000,
  expires_at_ms: time + 604_800_000,
  found_at_ms: null,
  revision: 1,
  retention_grace: false,
  roi: { x: 0, y: 0, width: 10, height: 10 },
  reference_media: {
    id: "media-1",
    role: "Reference",
    content_type: "image/jpeg",
    width: 10,
    height: 10,
    byte_length: 64,
    created_at_ms: time - 2000,
    availability: "Available",
  },
};

function setupView(profile: FrontendProfile, proximity: Proximity) {
  const snapshot: Snapshot = {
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
  vi.mocked(useObjectRecord).mockReturnValue({
    object: targetObject,
    result: { kind: "ok", status: 200, data: targetObject },
    snapshotAtRead: snapshot,
    absence: undefined,
    retry: vi.fn(),
  });
}

test("ble-terminal-v1 shows Proximity sensor on Search Setup", () => {
  setupView(makeProfile("ble-terminal-v1"), {
    state: "Warning",
    warning_latched: true,
    distance_mm: 150,
    sample_seq: 1,
    source_epoch: "ble-terminal-1",
    observed_at_ms: time,
  });

  render(<SearchSetupScreen objectId="obj-1" />);
  expect(screen.getByText("Proximity sensor")).toBeTruthy();
  expect(screen.queryByText("Simulated proximity")).toBeNull();
});

test("pure simulation profiles preserve Simulated proximity on Search Setup", () => {
  setupView(makeProfile("fixture-review-v1"), {
    state: "Unknown",
    warning_latched: false,
    distance_mm: null,
    sample_seq: null,
    source_epoch: null,
    observed_at_ms: null,
  });

  render(<SearchSetupScreen objectId="obj-1" />);
  expect(screen.getByText("Simulated proximity")).toBeTruthy();
});

test("ble-terminal-camera-v1 shows Robot preview, requires RobotVideo Ready, and avoids simulated command copy", () => {
  const profile = makeProfile("ble-terminal-camera-v1");
  setupView(profile, {
    state: "Clear",
    warning_latched: false,
    distance_mm: 500,
    sample_seq: 1,
    source_epoch: "ble-terminal-1",
    observed_at_ms: time,
  });
  const view = vi.mocked(useRuntimeView).mock.results[0] ? undefined : undefined;
  void view;
  const unavailableRobotSnapshot: Snapshot = {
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
        ready("Backend"), ready("Storage"), ready("Command"),
        { component: "RobotVideo", status: "Unavailable", cause_codes: ["NOT_READY"] },
        ready("DisplayedRobotVideo"), ready("Webcam"), ready("Controller"), ready("AI"), ready("Workspace"),
        ready("QualificationProfile"),
      ],
      can_resume: false,
      can_start: { Gestures: false, Controller: false },
    },
    failures: [],
    pending_candidate: null,
    operations: [],
    lease: { state: "Owned", owner_client_id: "client", control_generation: 1, can_acquire: false },
    proximity: { state: "Clear", warning_latched: false, distance_mm: 500, sample_seq: 1, source_epoch: "ble-terminal-1", observed_at_ms: time },
    retention: {
      settings: { retention_days: 7, revision: 1, updated_at_ms: time },
      deletion: { status: "Complete", remaining_objects: 0, remaining_files: 0, error_code: null },
      active_object_expires_at_ms: null,
      active_object_grace: false,
    },
  };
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
      readiness: unavailableRobotSnapshot.readiness,
    },
    snapshot: unavailableRobotSnapshot,
    workspace: { eventsLive: true, previewLive: true, webcamLive: true, controlling: true, usable: true, acquiring: false },
  });

  const { rerender } = render(<SearchSetupScreen objectId="obj-1" />);
  expect(screen.getByRole("heading", { name: "Robot preview" })).toBeTruthy();
  expect(screen.queryByRole("heading", { name: "Simulated robot preview" })).toBeNull();
  expect(screen.getByText("Not live")).toBeTruthy();
  expect(screen.getByText(/LAF_ROBOT_CAMERA_URL/)).toBeTruthy();

  const readySnapshot: Snapshot = {
    ...unavailableRobotSnapshot,
    readiness: {
      ...unavailableRobotSnapshot.readiness,
      components: [
        ready("Backend"), ready("Storage"), ready("Command"), ready("RobotVideo"), ready("DisplayedRobotVideo"),
        ready("Webcam"), ready("Controller"), ready("AI"), ready("Workspace"), ready("QualificationProfile"),
      ],
      can_start: { Gestures: true, Controller: true },
    },
  };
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
      readiness: readySnapshot.readiness,
    },
    snapshot: readySnapshot,
    workspace: { eventsLive: true, previewLive: true, webcamLive: true, controlling: true, usable: true, acquiring: false },
  });

  rerender(<SearchSetupScreen objectId="obj-1" />);
  expect(screen.getByText("Live preview")).toBeTruthy();
  expect(screen.getByText(/HC-05 BLE commands are active/)).toBeTruthy();
  expect(screen.queryByText(/Commands are simulated/i)).toBeNull();
});

test("pure simulation profiles preserve Simulated robot preview and simulated command notice on Search Setup", () => {
  const profile = makeProfile("fixture-review-v1");
  setupView(profile, {
    state: "Unknown",
    warning_latched: false,
    distance_mm: null,
    sample_seq: null,
    source_epoch: null,
    observed_at_ms: null,
  });
  const readySnapshot: Snapshot = {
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
      can_start: { Gestures: true, Controller: true },
    },
    failures: [],
    pending_candidate: null,
    operations: [],
    lease: { state: "Owned", owner_client_id: "client", control_generation: 1, can_acquire: false },
    proximity: { state: "Unknown", warning_latched: false, distance_mm: null, sample_seq: null, source_epoch: null, observed_at_ms: null },
    retention: {
      settings: { retention_days: 7, revision: 1, updated_at_ms: time },
      deletion: { status: "Complete", remaining_objects: 0, remaining_files: 0, error_code: null },
      active_object_expires_at_ms: null,
      active_object_grace: false,
    },
  };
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
      readiness: readySnapshot.readiness,
    },
    snapshot: readySnapshot,
    workspace: { eventsLive: true, previewLive: true, webcamLive: true, controlling: true, usable: true, acquiring: false },
  });

  render(<SearchSetupScreen objectId="obj-1" />);
  expect(screen.getByRole("heading", { name: "Simulated robot preview" })).toBeTruthy();
  expect(screen.getByText(/Commands are simulated\./)).toBeTruthy();
});
