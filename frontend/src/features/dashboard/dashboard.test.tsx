// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { RuntimeProvider, useRuntime } from "@/features/runtime";
import type { Component, FrontendProfile, Object as ObjectRecord, Session, SessionPage, Snapshot } from "@/generated/api-v1";
import type { ApplicationTransport, Endpoint, HttpRequest, ReadResult } from "@/lib/transport";
import { DashboardScreen } from "./index";

afterEach(cleanup);

const serverTime = 1_800_000_000_000;
const unavailable = { kind: "unavailable" } as const;
const ok = <T,>(data: T) => ({ kind: "ok", status: 200, data } as const);

function object(id: string): ObjectRecord {
  return {
    id, name: `Object ${id}`, status: "Lost", registered_at_ms: serverTime - 2000, expires_at_ms: serverTime + 604_798_000,
    found_at_ms: null, revision: 1, retention_grace: false, roi: { x: 0, y: 0, width: 1, height: 1 },
    reference_media: {
      id: `media-${id}`, role: "Reference", content_type: "image/png", width: 1, height: 1, byte_length: 64,
      created_at_ms: serverTime - 2000, availability: "Missing",
    },
  };
}

function stoppedSession(id: string, objectId: string): Session {
  return {
    id, object_id: objectId, state: "Ended", end_reason: "Stopped", control_mode: "Controller",
    started_at_ms: serverTime - 1000, ended_at_ms: serverTime - 500, revision: 2, pause_causes: [],
  };
}

function transport(owners: ObjectRecord[], history: (owner: string) => Promise<ReadResult<SessionPage>>) {
  const request = vi.fn(async (route: Endpoint, params: HttpRequest<Endpoint>) => {
    if (route === "GET /objects") return ok({ items: owners, next_cursor: "more-objects" });
    if (route === "GET /objects/{id}/sessions" && params.id) return history(params.id);
    return unavailable;
  });
  const adapter: ApplicationTransport = {
    bootstrap: async () => ok({
      backend_boot_id: "boot", client_id: "client", capability: "capability", server_time_ms: serverTime, qualification_profile: null,
    }),
    get: vi.fn(async () => unavailable),
    request: request as ApplicationTransport["request"],
    snapshot: async () => unavailable,
    connectEvents: vi.fn(() => ({ kind: "unavailable" as const })),
    connectFrames: vi.fn(() => ({ kind: "unavailable" as const })),
    emergency: vi.fn(async () => unavailable),
    media: vi.fn(async () => unavailable),
    dispose: () => {},
  };
  return { adapter, request };
}

function SwitchScope() {
  const runtime = useRuntime();
  return <button onClick={() => runtime?.select("replacement")}>Switch sample scope</button>;
}

test("reads only bounded pages, cancels obsolete reads and removes a missing owner and its links", async () => {
  const deferred = Promise.withResolvers<ReadResult<SessionPage>>();
  const pending = Promise.withResolvers<ReadResult<SessionPage>>();
  const first = transport([object("c"), object("b"), object("a")], () => deferred.promise);
  const second = transport([object("removed"), object("current"), object("pending")], async (owner) => {
    if (owner === "pending") return pending.promise;
    if (owner === "removed") return { kind: "api-error", status: 410, error: { code: "EXPIRED", message: "Expired", retryable: false } };
    return ok({ items: [stoppedSession("current-session", owner)], next_cursor: "more-sessions" });
  });
  const openTransport = async (id: string) => ({ transport: id === "idle" ? first.adapter : second.adapter });
  render(<RuntimeProvider openTransport={openTransport}><SwitchScope /><DashboardScreen /></RuntimeProvider>);

  const objects = screen.getByRole("region", { name: "Recent objects" });
  const searches = screen.getByRole("region", { name: "Recent searches" });
  await within(objects).findByRole("link", { name: /Object c/ });
  expect(within(searches).getByRole("status").textContent).toContain("Loading recent searches");
  await waitFor(() => expect(first.request.mock.calls.map(([route, { id, query }]) => ({ route, id, query }))).toEqual([
    { route: "GET /health" },
    { route: "GET /objects", query: { limit: 3 } },
    { route: "GET /objects/{id}/sessions", id: "c", query: { limit: 3 } },
    { route: "GET /objects/{id}/sessions", id: "b", query: { limit: 3 } },
    { route: "GET /objects/{id}/sessions", id: "a", query: { limit: 3 } },
  ]));
  expect(first.adapter.get).not.toHaveBeenCalled();
  expect(first.adapter.media).not.toHaveBeenCalled();
  expect(first.adapter.emergency).not.toHaveBeenCalled();

  await userEvent.click(screen.getByRole("button", { name: "Switch sample scope" }));
  await within(searches).findByRole("link", { name: /Object current/ });
  expect(first.request.mock.calls.filter(([route]) => route.endsWith("/sessions"))
    .every(([, params]) => params.signal?.aborted)).toBe(true);
  await act(async () => deferred.resolve(ok({ items: [stoppedSession("stale-session", "c")], next_cursor: null })));
  expect(within(objects).queryByRole("link", { name: /Object removed|Object c\b/ })).toBeNull();
  expect(within(searches).queryByRole("link", { name: /Object c\b/ })).toBeNull();
  expect(within(searches).getByRole("status").textContent).toContain("Recent searches incomplete");
  await act(async () => pending.resolve(ok({ items: [], next_cursor: null })));
});

test("uses current reported grace and revalidates an expired grace owner on wake", async () => {
  const owners = [{ ...object("grace"), expires_at_ms: serverTime - 1, retention_grace: true }];
  const fixture = transport(owners, async (owner) => ok({ items: [stoppedSession("grace-session", owner)], next_cursor: null }));
  const openTransport = async () => ({ transport: fixture.adapter });
  render(<RuntimeProvider openTransport={openTransport}><DashboardScreen /></RuntimeProvider>);

  const objects = screen.getByRole("region", { name: "Recent objects" });
  const searches = screen.getByRole("region", { name: "Recent searches" });
  await within(searches).findByRole("link", { name: /Object grace/ });
  expect(within(objects).getByRole("link", { name: /Object grace/ })).toBeTruthy();
  owners.length = 0;
  fireEvent.focus(window);
  await waitFor(() => expect(within(objects).queryByRole("link", { name: /Object grace/ })).toBeNull());
  expect(within(searches).queryByRole("link", { name: /Object grace/ })).toBeNull();
});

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
const notReady = (component: Component["component"]): Component => ({ component, status: "Unavailable", cause_codes: ["NOT_READY"] });
const allReady: Component[] = [
  ready("Backend"), ready("Storage"), ready("Command"), ready("RobotVideo"), ready("DisplayedRobotVideo"),
  ready("Webcam"), ready("Controller"), ready("AI"), ready("Workspace"), ready("QualificationProfile"),
];
const idleWorkspace = allReady.map(({ component }) =>
  component === "DisplayedRobotVideo" || component === "Workspace" ? notReady(component) : ready(component));

function renderReadinessDashboard(profile: FrontendProfile, components: Component[], activeSession: Session | null = null) {
  const readiness: Snapshot["readiness"] = {
    components: components as Snapshot["readiness"]["components"],
    can_resume: false,
    can_start: { Gestures: false, Controller: false },
  };
  const health = {
    backend_boot_id: "boot",
    process_status: "Healthy" as const,
    initialization: "Ready" as const,
    storage_integrity: "Healthy" as const,
    active_session_state: activeSession?.state ?? null,
    operational_state: activeSession ? "Searching" as const : "Idle" as const,
    readiness,
  };
  const snapshot: Snapshot = {
    protocol_version: 1,
    backend_boot_id: "boot",
    event_seq: 1,
    qualification_profile_id: profile.profile_id,
    qualification_profile: profile,
    active_session: activeSession,
    active_object: activeSession ? object(activeSession.object_id) : null,
    runtime: {
      effective_session_state: activeSession?.state ?? null, motion_permission: "Disarmed", control_generation: 1,
      persistence_pending: false,
    },
    readiness,
    failures: [],
    pending_candidate: null,
    operations: [],
    lease: { state: "Unowned", owner_client_id: null, control_generation: 1, can_acquire: true },
    proximity: { state: "Warning", warning_latched: true, distance_mm: 150, sample_seq: 1, source_epoch: "ble-terminal-1", observed_at_ms: serverTime },
    retention: {
      settings: { retention_days: 7, revision: 1, updated_at_ms: serverTime },
      deletion: { status: "Complete", remaining_objects: 0, remaining_files: 0, error_code: null },
      active_object_expires_at_ms: null,
      active_object_grace: false,
    },
  };
  const get = vi.fn(async (route: Endpoint) => (route === "GET /health" ? ok(health) : unavailable));
  const request = vi.fn(async (route: Endpoint) => {
    if (route === "GET /health") return ok(health);
    if (route === "GET /objects") return ok({ items: [], next_cursor: null });
    return unavailable;
  });
  const adapter: ApplicationTransport = {
    bootstrap: async () => ok({
      backend_boot_id: "boot", client_id: "client", capability: "capability", server_time_ms: serverTime, qualification_profile: profile,
    }),
    get: get as unknown as ApplicationTransport["get"],
    request: request as unknown as ApplicationTransport["request"],
    snapshot: async () => ok(snapshot),
    connectEvents: vi.fn(() => ({ kind: "unavailable" as const })),
    connectFrames: vi.fn(() => ({ kind: "unavailable" as const })),
    emergency: vi.fn(async () => unavailable),
    media: vi.fn(async () => unavailable),
    dispose: () => {},
  };
  render(<RuntimeProvider recordsMode openTransport={async () => ({ transport: adapter })}><DashboardScreen /></RuntimeProvider>);
}

test.each([
  ["ble-terminal-v1", "Proximity sensor", "Simulated proximity", "Recorded robot video"],
  ["ble-terminal-camera-v1", "Proximity sensor", "Simulated proximity", "ESP32-CAM robot camera"],
  ["fixture-review-v1", "Simulated proximity", "Proximity sensor", "Simulated robot video"],
] as const)("displays %s proximity and camera labels on Dashboard", async (profileId, expectedLabel, unexpectedLabel, expectedCameraLabel) => {
  renderReadinessDashboard(makeProfile(profileId), allReady);
  const observations = await screen.findByRole("list", { name: "Device observations" });
  expect(within(observations).getByText(expectedLabel)).toBeTruthy();
  expect(within(observations).getByText(expectedCameraLabel)).toBeTruthy();
  expect(within(observations).queryByText(unexpectedLabel)).toBeNull();
});

test("idle Dashboard with Ready hardware shows no red workspace rows and a non-danger notice", async () => {
  renderReadinessDashboard(makeProfile("ble-terminal-camera-v1"), idleWorkspace);
  const readiness = screen.getByRole("region", { name: "Device readiness" });
  await within(readiness).findByText("Gestures hardware ready");
  const observations = within(readiness).getByRole("list", { name: "Device observations" });
  expect(within(observations).queryByText("Displayed robot video")).toBeNull();
  expect(within(observations).queryByText("Search workspace")).toBeNull();
  expect(within(observations).queryByText("Unavailable")).toBeNull();
  expect(within(readiness).queryByText(/requirements unavailable/)).toBeNull();
  expect(readiness.querySelector(".notice.tone-danger")).toBeNull();
  expect(readiness.querySelector(".notice.tone-info")?.textContent).toContain("Open Search Setup");
});

test("Dashboard keeps red workspace rows for an active search and for idle hardware failures", async () => {
  const active: Session = {
    id: "active-search", object_id: "wallet", state: "Searching", end_reason: null, control_mode: "Gestures",
    started_at_ms: serverTime - 1000, ended_at_ms: null, revision: 1, pause_causes: [],
  };
  renderReadinessDashboard(makeProfile("ble-terminal-camera-v1"), idleWorkspace, active);
  let readiness = screen.getByRole("region", { name: "Device readiness" });
  await within(readiness).findByText("Gestures requirements unavailable");
  let observations = within(readiness).getByRole("list", { name: "Device observations" });
  for (const name of ["Displayed robot video", "Search workspace"]) {
    const row = within(observations).getByRole("link", { name }).closest("li");
    expect(row?.textContent).toContain("Unavailable");
  }
  expect(readiness.querySelector(".notice.tone-danger")).not.toBeNull();
  cleanup();

  const failing = idleWorkspace.map((observation) => observation.component === "Command" ? notReady("Command") : observation);
  renderReadinessDashboard(makeProfile("ble-terminal-camera-v1"), failing);
  readiness = screen.getByRole("region", { name: "Device readiness" });
  await within(readiness).findByText("Gestures requirements unavailable");
  observations = within(readiness).getByRole("list", { name: "Device observations" });
  expect(within(observations).getByRole("link", { name: "Search workspace" })).toBeTruthy();
  expect(within(observations).getByRole("link", { name: "HC-05 BLE serial terminal" })).toBeTruthy();
  expect(readiness.querySelector(".notice.tone-danger")).not.toBeNull();
});
