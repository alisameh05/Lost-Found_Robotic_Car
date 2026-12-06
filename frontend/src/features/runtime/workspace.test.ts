// @vitest-environment jsdom

import { afterEach, expect, test, vi } from "vitest";
import type {
  Component, EventEnvelope, FrameMetadata, FrontendProfile, Snapshot, WorkspaceHeartbeat,
} from "@/generated/api-v1";
import { createFixtureHarness } from "@/lib/create-transport";
import { parseFrameEnvelope } from "@/lib/frame-display";
import { socketOffer, type ApplicationTransport, type ClientContext, type EventSocket, type ReadSocket, type SocketObserver } from "@/lib/transport";
import { openWorkspace, type WorkspaceView } from "./workspace";
import { validSnapshot } from "./workspace-events";

const sampleTime = Date.UTC(2026, 10, 13, 12);
const leaseToken = "BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBA";

function encodeRobotFrame(metadata: FrameMetadata, jpeg: Uint8Array) {
  const header = new TextEncoder().encode(JSON.stringify(metadata));
  const packet = new Uint8Array(4 + header.byteLength + jpeg.byteLength);
  new DataView(packet.buffer).setUint32(0, header.byteLength, false);
  packet.set(header, 4);
  packet.set(jpeg, 4 + header.byteLength);
  return packet;
}

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  document.body.innerHTML = "";
});

async function setupHarness(options: { acceptHeartbeat?: (body: WorkspaceHeartbeat) => boolean } = {}) {
  const harness = await createFixtureHarness();
  const fixture = harness.open("ready");
  const fixtureBoot = await fixture.transport.bootstrap();
  if (fixtureBoot.kind !== "ok") throw new Error("Expected fixture bootstrap");
  const fixtureSnap = await fixture.transport.snapshot({ context: fixtureBoot.data });
  if (fixtureSnap.kind !== "ok") throw new Error("Expected fixture snapshot");
  const fixtureObjects = await fixture.transport.request("GET /objects", { context: fixtureBoot.data });
  if (fixtureObjects.kind !== "ok" || !fixtureObjects.data.items.length) throw new Error("Expected fixture object");
  const sampleObject = fixtureObjects.data.items[0];
  const ticketRes = await fixture.transport.request("POST /websocket-tickets", {
    context: fixtureBoot.data,
    body: { client_id: fixtureBoot.data.client_id, channel: "robot-video" },
  });
  if (ticketRes.kind !== "ok") throw new Error("Expected robot-video ticket");
  let probeSocket: ReadSocket | undefined;
  const sampleBytes = await new Promise<Uint8Array>((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("Expected initial fixture robot frame")), 1000);
    const probe = fixture.transport.connectFrames(
      { context: fixtureBoot.data }, "robot", socketOffer("robot-video", ticketRes.data.ticket),
      {
        closed() {},
        message(bytes) { clearTimeout(timer); resolve(bytes); },
      },
    );
    if (probe.kind !== "ok") { clearTimeout(timer); reject(new Error("Expected fixture frame stream")); return; }
    probeSocket = probe.data;
  });
  probeSocket?.close();
  fixture.transport.dispose();

  const phase06Profile: FrontendProfile = {
    ...fixtureBoot.data.qualification_profile!,
    profile_id: "phase-06-v1",
    heartbeat_interval_ms: 100,
    heartbeat_deadline_ms: 350,
    display_deadline_ms: 600,
    capture_age_limit_ms: 750,
  };
  const parsed = parseFrameEnvelope(sampleBytes, phase06Profile, "robot");
  if (!parsed) throw new Error("Expected valid fixture robot frame");
  const { metadata: sampleMetadata, jpeg: sampleJpeg } = parsed;

  vi.useFakeTimers();
  vi.setSystemTime(sampleTime);
  let now = sampleTime;
  const focused = { value: true };
  vi.spyOn(document, "hasFocus").mockImplementation(() => focused.value);
  const contexts = new WeakMap<HTMLCanvasElement, {
    drawImage: ReturnType<typeof vi.fn>;
    clearRect: ReturnType<typeof vi.fn>;
    save: ReturnType<typeof vi.fn>;
    restore: ReturnType<typeof vi.fn>;
    strokeRect: ReturnType<typeof vi.fn>;
    fillRect: ReturnType<typeof vi.fn>;
    fillText: ReturnType<typeof vi.fn>;
    setLineDash: ReturnType<typeof vi.fn>;
    measureText: ReturnType<typeof vi.fn>;
    isContextLost: () => boolean;
    strokeStyle: string;
    fillStyle: string;
    lineWidth: number;
    font: string;
    textBaseline: CanvasTextBaseline;
  }>();
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockImplementation(function (this: HTMLCanvasElement) {
    let ctx = contexts.get(this);
    if (!ctx) {
      ctx = {
        drawImage: vi.fn(),
        clearRect: vi.fn(),
        save: vi.fn(),
        restore: vi.fn(),
        strokeRect: vi.fn(),
        fillRect: vi.fn(),
        fillText: vi.fn(),
        setLineDash: vi.fn(),
        measureText: vi.fn((text: string) => ({ width: text.length * 6 })),
        isContextLost: () => false,
        strokeStyle: "",
        fillStyle: "",
        lineWidth: 1,
        font: "",
        textBaseline: "alphabetic",
      };
      contexts.set(this, ctx);
    }
    return ctx as unknown as CanvasRenderingContext2D;
  });
  vi.spyOn(HTMLCanvasElement.prototype, "getBoundingClientRect").mockImplementation(() => ({
    width: 640, height: 480, top: 0, left: 0, right: 640, bottom: 480, x: 0, y: 0, toJSON: () => ({}),
  }) as DOMRect);
  Object.defineProperty(HTMLCanvasElement.prototype, "clientWidth", { configurable: true, get: () => 640 });
  Object.defineProperty(HTMLCanvasElement.prototype, "clientHeight", { configurable: true, get: () => 480 });
  Object.defineProperty(HTMLElement.prototype, "checkVisibility", {
    configurable: true,
    value(this: HTMLElement) { return this.isConnected; },
  });
  Object.defineProperty(globalThis, "ResizeObserver", {
    configurable: true,
    value: class { observe() {} disconnect() {} },
  });
  Object.defineProperty(globalThis, "createImageBitmap", {
    configurable: true,
    value: vi.fn(async () => ({
      width: sampleMetadata.width,
      height: sampleMetadata.height,
      close: vi.fn(),
    })),
  });

  const context: ClientContext = {
    backend_boot_id: fixtureSnap.data.backend_boot_id,
    capability: fixtureBoot.data.capability,
    client_id: fixtureBoot.data.client_id,
    qualification_profile: phase06Profile,
  };
  const heartbeats: Array<{ at: number; body: WorkspaceHeartbeat }> = [];
  const requests: string[] = [];
  let eventObserver: SocketObserver<EventEnvelope> | undefined;
  let frameObserver: SocketObserver<Uint8Array> | undefined;
  let currentSnapshot: Snapshot = {
    ...fixtureSnap.data,
    qualification_profile_id: phase06Profile.profile_id,
    qualification_profile: phase06Profile,
    event_seq: 1,
    active_session: null,
    active_object: null,
    pending_candidate: null,
    failures: [],
    operations: [],
    readiness: {
      components: fixtureSnap.data.readiness.components.map((c) => ({
        ...c, status: "Ready" as const, cause_codes: [],
      })) as unknown as Snapshot["readiness"]["components"],
      can_start: { Gestures: false, Controller: false },
      can_resume: false,
    },
    lease: { state: "Unowned", owner_client_id: null, control_generation: 1, can_acquire: true },
    runtime: { effective_session_state: null, motion_permission: "Disarmed", control_generation: 1, persistence_pending: false },
  };

  const eventSocket: EventSocket = {
    protocol: "laf.v1",
    close: vi.fn(),
    heartbeat: (body) => {
      heartbeats.push({ at: Date.now() - sampleTime, body });
      return options.acceptHeartbeat ? options.acceptHeartbeat(body) : true;
    },
  };
  const frameSocket: ReadSocket = { protocol: "laf.v1", close: vi.fn() };

  const transport = {
    bootstrap: vi.fn(),
    snapshot: vi.fn(),
    media: vi.fn(),
    emergency: vi.fn(),
    dispose: vi.fn(),
    get: vi.fn(),
    request: vi.fn(async (route: string, req: { body?: unknown }) => {
      requests.push(route);
      if (route === "POST /websocket-tickets") {
        return { kind: "ok" as const, status: 200, data: { ticket: leaseToken, expires_at_ms: now + 10_000 } };
      }
      if (route === "POST /control-lease") {
        const body = req.body as { request_id: string; session_id: string | null };
        const nextGen = currentSnapshot.lease.control_generation + 1;
        currentSnapshot = {
          ...currentSnapshot,
          event_seq: currentSnapshot.event_seq + 1,
          readiness: {
            ...currentSnapshot.readiness,
            can_start: body.session_id === null ? { Gestures: true, Controller: true } : { Gestures: false, Controller: false },
          },
          lease: { state: "Owned", owner_client_id: context.client_id, control_generation: nextGen, can_acquire: false },
          runtime: { ...currentSnapshot.runtime, control_generation: nextGen },
        };
        return {
          kind: "ok" as const,
          status: 200,
          data: {
            request_id: body.request_id,
            client_lease_id: leaseToken,
            control_generation: nextGen,
            lease: currentSnapshot.lease,
            snapshot: currentSnapshot,
          },
        };
      }
      if (route === "POST /control-lease/release") {
        const body = req.body as { request_id: string };
        return {
          kind: "ok" as const,
          status: 200,
          data: {
            request_id: body.request_id,
            client_lease_id: null,
            control_generation: currentSnapshot.lease.control_generation + 1,
            lease: { state: "Unowned", owner_client_id: null, control_generation: currentSnapshot.lease.control_generation + 1, can_acquire: true },
            snapshot: currentSnapshot,
          },
        };
      }
      throw new Error(`Unexpected request: ${route}`);
    }),
    connectEvents: vi.fn((_req, _offer, observer: SocketObserver<EventEnvelope>) => {
      eventObserver = observer;
      return { kind: "ok" as const, data: eventSocket };
    }),
    connectFrames: vi.fn((_req, source: string, _offer, observer: SocketObserver<Uint8Array>) => {
      if (source === "robot") frameObserver = observer;
      return { kind: "ok" as const, data: frameSocket };
    }),
  } as unknown as ApplicationTransport;

  let view: WorkspaceView | undefined;
  const host = document.createElement("div");
  document.body.append(host);
  const workspace = openWorkspace({
    transport,
    context,
    profile: phase06Profile,
    connectedBackend: true,
    serverTime: () => now,
    update: (next) => { view = next; },
    snapshot: () => {},
    recover: () => {},
  });

  function pushSnapshot(next: Snapshot) {
    if (!validSnapshot(next, context.backend_boot_id)) {
      throw new Error(`Invalid test snapshot: event_seq=${next.event_seq}`);
    }
    currentSnapshot = next;
    eventObserver?.message({
      protocol_version: 1,
      backend_boot_id: context.backend_boot_id,
      event_seq: next.event_seq,
      session_id: next.active_session?.id ?? null,
      session_revision: next.active_session?.revision ?? null,
      occurred_at_ms: now,
      type: "snapshot",
      payload: next,
    });
  }

  function pushFrame(sequence: number, aiObservation?: FrameMetadata["ai_observation"]) {
    frameObserver?.message(encodeRobotFrame({
      ...sampleMetadata,
      capture_seq: sequence,
      frame_id: `robot-frame-${sequence}`,
      received_at_ms: now,
      capture_age_bound_ms: 10,
      source_capture_us: sequence * 100_000,
      ...(aiObservation !== undefined ? { ai_observation: aiObservation } : {}),
    }, sampleJpeg));
  }

  function setComponent(next: Snapshot, component: Component["component"], status: Component["status"]): Snapshot {
    return {
      ...next,
      readiness: {
        ...next.readiness,
        components: next.readiness.components.map((c) => (c.component === component ? { ...c, status } : c)) as unknown as Snapshot["readiness"]["components"],
      },
    };
  }

  async function advance(ms: number) {
    now += ms;
    await vi.advanceTimersByTimeAsync(ms);
  }

  return {
    workspace, host, context, phase06Profile, sampleObject, heartbeats, requests, focused, contexts,
    get view() { return view!; },
    get snapshot() { return currentSnapshot; },
    pushSnapshot, pushFrame, setComponent, advance,
  };
}

async function enterLiveSearch(h: Awaited<ReturnType<typeof setupHarness>>) {
  h.workspace.mount(h.host);
  await h.advance(0);
  h.pushSnapshot(h.snapshot);
  h.pushFrame(1);
  await h.advance(0);
  expect(h.view.eventsLive).toBe(true);
  expect(h.view.previewLive).toBe(true);
  expect(h.view.usable).toBe(true);
  await h.workspace.acquire();
  h.pushSnapshot(h.snapshot);
  await h.advance(0);
  expect(h.view.controlling).toBe(true);

  const startActionId = crypto.randomUUID();
  const session = {
    id: "session-1",
    object_id: h.sampleObject.id,
    control_mode: "Controller" as const,
    state: "Searching" as const,
    started_at_ms: sampleTime,
    ended_at_ms: null,
    end_reason: null,
    revision: 1,
    pause_causes: [] as [],
  };
  h.workspace.expectStart({
    action_id: startActionId,
    client_id: h.context.client_id,
    client_lease_id: leaseToken,
    object_id: session.object_id,
    expected_revision: h.sampleObject.revision,
    control_mode: session.control_mode,
  });
  const started: Snapshot = {
    ...h.snapshot,
    event_seq: h.snapshot.event_seq + 1,
    active_session: session,
    active_object: h.sampleObject,
    runtime: { ...h.snapshot.runtime, effective_session_state: "Searching" },
    readiness: { ...h.snapshot.readiness, can_start: { Gestures: false, Controller: false } },
    retention: { ...h.snapshot.retention, active_object_expires_at_ms: h.sampleObject.expires_at_ms, active_object_grace: false },
    operations: [{
      action_id: startActionId,
      request_id: null,
      persistence: "Committed",
      error: null,
      result: { object: null, session, match: null, settings: null, deletion: null },
    }],
  };
  h.pushSnapshot(started);
  const liveHost = document.createElement("div");
  document.body.append(liveHost);
  h.workspace.mount(liveHost, undefined, session.id);
  h.pushFrame(2);
  await h.advance(0);
  return { session, liveHost };
}

test("sends null liveness heartbeats across motion-generation rotation and sends immediately on each draw until DisplayedRobotVideo is Ready", async () => {
  const h = await setupHarness();
  try {
    await enterLiveSearch(h);
    const beforeRotation = h.heartbeats.length;

    // Advance control_generation as the backend does on Arming, with DisplayedRobotVideo Unavailable.
    const rotated = h.setComponent({
      ...h.snapshot,
      event_seq: h.snapshot.event_seq + 1,
      lease: { ...h.snapshot.lease, control_generation: 3 },
      runtime: { ...h.snapshot.runtime, effective_session_state: "Searching", motion_permission: "Arming", control_generation: 3 },
    }, "DisplayedRobotVideo", "Unavailable");
    h.pushSnapshot(rotated);

    // Withhold robot frames for 300 ms: client must keep heartbeating at <= 100 ms intervals with null frame.
    await h.advance(100);
    await h.advance(100);
    await h.advance(100);

    const duringOutage = h.heartbeats.slice(beforeRotation);
    expect(duringOutage.length).toBeGreaterThanOrEqual(3);
    for (const entry of duringOutage) {
      expect(entry.body.control_generation).toBe(3);
      expect(entry.body.displayed_robot_frame).toBeNull();
    }
    for (let i = 1; i < duringOutage.length; i++) {
      expect(duringOutage[i].at - duringOutage[i - 1].at).toBeLessThanOrEqual(h.phase06Profile.heartbeat_interval_ms);
    }

    // First draw after reset (e.g. a pre-rotation frame): sent immediately, without waiting for the 100 ms tick.
    const countBeforePre = h.heartbeats.length;
    await h.advance(25);
    h.pushFrame(3);
    await Promise.resolve();
    await Promise.resolve();
    expect(h.heartbeats.length).toBe(countBeforePre + 1);
    expect(h.heartbeats.at(-1)?.body.displayed_robot_frame?.frame_id).toBe("robot-frame-3");

    // Second draw while DisplayedRobotVideo is still Unavailable: must also trigger an immediate heartbeat.
    const countBeforePost = h.heartbeats.length;
    await h.advance(25);
    h.pushFrame(4);
    await Promise.resolve();
    await Promise.resolve();
    expect(h.heartbeats.length).toBe(countBeforePost + 1);
    expect(h.heartbeats.at(-1)?.body.displayed_robot_frame?.frame_id).toBe("robot-frame-4");

    // Snapshot confirms DisplayedRobotVideo Ready in gen 3; subsequent draws follow the normal 100 ms cadence.
    h.pushSnapshot(h.setComponent({
      ...h.snapshot,
      event_seq: h.snapshot.event_seq + 1,
    }, "DisplayedRobotVideo", "Ready"));
    const countAfterReady = h.heartbeats.length;
    await h.advance(20);
    h.pushFrame(5);
    await Promise.resolve();
    await Promise.resolve();
    expect(h.heartbeats.length).toBe(countAfterReady);
  } finally {
    h.workspace.dispose();
  }
});

test("preserves fail-closed focus loss, rejection handling, and Start handoff isolation", async () => {
  let rejectNext = false;
  const h = await setupHarness({ acceptHeartbeat: () => !rejectNext });
  try {
    h.workspace.mount(h.host);
    await h.advance(0);
    h.pushSnapshot(h.snapshot);
    h.pushFrame(1);
    await h.advance(0);
    await h.workspace.acquire();
    h.pushSnapshot(h.snapshot);
    await h.advance(0);

    // During Start handoff (waitingForWorkspace), no null heartbeat may be sent.
    const startHandoffId = crypto.randomUUID();
    const session = {
      id: "session-handoff",
      object_id: h.sampleObject.id,
      control_mode: "Controller" as const,
      state: "Searching" as const,
      started_at_ms: sampleTime,
      ended_at_ms: null,
      end_reason: null,
      revision: 1,
      pause_causes: [] as [],
    };
    h.workspace.expectStart({
      action_id: startHandoffId,
      client_id: h.context.client_id,
      client_lease_id: leaseToken,
      object_id: session.object_id,
      expected_revision: h.sampleObject.revision,
      control_mode: session.control_mode,
    });
    h.pushSnapshot({
      ...h.snapshot,
      event_seq: h.snapshot.event_seq + 1,
      active_session: session,
      active_object: h.sampleObject,
      runtime: { ...h.snapshot.runtime, effective_session_state: "Searching" },
      readiness: { ...h.snapshot.readiness, can_start: { Gestures: false, Controller: false } },
      retention: { ...h.snapshot.retention, active_object_expires_at_ms: h.sampleObject.expires_at_ms, active_object_grace: false },
      operations: [{
        action_id: startHandoffId,
        request_id: null,
        persistence: "Committed",
        error: null,
        result: { object: null, session, match: null, settings: null, deletion: null },
      }],
    });
    const beforeHandoffWait = h.heartbeats.length;
    await h.advance(100);
    expect(h.heartbeats.length).toBe(beforeHandoffWait);

    // Complete handoff, then rotate generation and verify blur revokes immediately with null frame.
    const liveHost = document.createElement("div");
    document.body.append(liveHost);
    h.workspace.mount(liveHost, undefined, session.id);
    h.pushFrame(2);
    await h.advance(0);

    h.pushSnapshot(h.setComponent({
      ...h.snapshot,
      event_seq: h.snapshot.event_seq + 1,
      lease: { ...h.snapshot.lease, control_generation: 3 },
      runtime: { ...h.snapshot.runtime, effective_session_state: "Searching", motion_permission: "Arming", control_generation: 3 },
    }, "DisplayedRobotVideo", "Unavailable"));
    await Promise.resolve();
    expect(h.heartbeats.at(-1)?.body.displayed_robot_frame).toBeNull();

    h.focused.value = false;
    window.dispatchEvent(new Event("blur"));
    expect(h.view.controlling).toBe(false);
    expect(h.heartbeats.at(-1)?.body).toMatchObject({
      workspace_focused: false,
      workspace_operational: false,
      displayed_robot_frame: null,
    });
    expect(h.requests.some((r) => r.includes("/actions"))).toBe(false);

    // Reacquire and confirm a rejected heartbeat clears control immediately.
    h.focused.value = true;
    window.dispatchEvent(new Event("focus"));
    await h.workspace.acquire();
    h.pushSnapshot(h.snapshot);
    rejectNext = true;
    await h.advance(100);
    expect(h.view.controlling).toBe(false);
  } finally {
    h.workspace.dispose();
  }
});

test("draws advisory AI overlay in frame pixel coordinates, tracks rolling rates, and clears overlay on pause or expiry", async () => {
  const h = await setupHarness();
  try {
    const { liveHost, session } = await enterLiveSearch(h);
    const robotCanvas = liveHost.querySelector("canvas")!;
    const robotCtx = h.contexts.get(robotCanvas)!;
    expect(robotCtx).toBeDefined();

    // Frame 3 and Frame 4 carry the same ai_observation.frame_id (no duplicate AI rate tick).
    await h.advance(100);
    h.pushFrame(3, { frame_id: "ai-1", capture_sequence: 3, box: null, confidence: null, state: "searching" });
    await h.advance(100);
    h.pushFrame(4, { frame_id: "ai-1", capture_sequence: 3, box: null, confidence: null, state: "searching" });
    await h.advance(100);
    expect(h.view.cameraFps).toBe(10);
    expect(h.view.aiInferenceRate).toBeNull();
    expect(h.view.aiObservation?.state).toBe("searching");
    expect(robotCtx.strokeRect).not.toHaveBeenCalled();

    // Frame 5 (200 ms after ai-1) updates ai_observation with candidate box.
    h.pushFrame(5, {
      frame_id: "ai-2", capture_sequence: 5,
      box: { x: 4, y: 6, width: 12, height: 10 }, confidence: 0.88, state: "candidate",
    });
    await h.advance(0);
    expect(h.view.aiInferenceRate).toBe(5);
    expect(h.view.aiObservation?.state).toBe("candidate");
    expect(robotCtx.strokeRect).toHaveBeenLastCalledWith(4, 6, 12, 10);
    expect(String(robotCtx.fillText.mock.calls.at(-1)?.[0])).toContain("Advisory");
    expect(String(robotCtx.fillText.mock.calls.at(-1)?.[0])).toContain("88%");

    // Frame 6 updates ai_observation with suppressed box.
    await h.advance(100);
    h.pushFrame(6, {
      frame_id: "ai-3", capture_sequence: 6,
      box: { x: 2, y: 3, width: 10, height: 8 }, confidence: 0.72, state: "suppressed",
    });
    await h.advance(0);
    expect(h.view.aiObservation?.state).toBe("suppressed");
    expect(robotCtx.strokeRect).toHaveBeenLastCalledWith(2, 3, 10, 8);
    expect(String(robotCtx.fillText.mock.calls.at(-1)?.[0])).toContain("Advisory");
    expect(String(robotCtx.fillText.mock.calls.at(-1)?.[0])).toContain("72%");
    expect(String(robotCtx.fillText.mock.calls.at(-1)?.[0])).toContain("Suppressed");

    // Pausing search redraws the clean offscreen copy and clears aiObservation.
    const drawCallsBeforePause = robotCtx.drawImage.mock.calls.length;
    h.pushSnapshot({
      ...h.snapshot,
      event_seq: h.snapshot.event_seq + 1,
      active_session: {
        ...session, state: "Paused", revision: 2,
        pause_causes: [{ cause: "ManualPause", failure_id: null }],
      },
      runtime: { ...h.snapshot.runtime, effective_session_state: "Paused" },
    });
    expect(robotCtx.drawImage.mock.calls.length).toBeGreaterThan(drawCallsBeforePause);
    expect(h.view.aiObservation).toBeNull();
    expect(h.view.aiInferenceRate).toBeNull();

    // Resuming and letting the displayed frame expire also redraws the clean frame and clears aiObservation.
    h.pushSnapshot({
      ...h.snapshot,
      event_seq: h.snapshot.event_seq + 1,
      active_session: { ...session, state: "Searching", revision: 3, pause_causes: [] },
      runtime: { ...h.snapshot.runtime, effective_session_state: "Searching" },
    });
    await h.advance(100);
    h.pushFrame(7, {
      frame_id: "ai-4", capture_sequence: 7,
      box: { x: 1, y: 2, width: 8, height: 6 }, confidence: 0.9, state: "candidate",
    });
    await h.advance(0);
    expect(h.view.aiObservation?.state).toBe("candidate");
    const drawCallsBeforeExpiry = robotCtx.drawImage.mock.calls.length;
    await h.advance(h.phase06Profile.display_deadline_ms);
    expect(robotCtx.drawImage.mock.calls.length).toBeGreaterThan(drawCallsBeforeExpiry);
    expect(h.view.aiObservation).toBeNull();
  } finally {
    h.workspace.dispose();
  }
});

test("expires aiObservation against the referenced frame display_deadline_ms even as newer frames keep arriving", async () => {
  const h = await setupHarness();
  try {
    const { liveHost } = await enterLiveSearch(h);
    const robotCanvas = liveHost.querySelector("canvas")!;
    const robotCtx = h.contexts.get(robotCanvas)!;

    // Frame 3 received at t=100 (capture_age_bound_ms=10, display_deadline_ms=600 -> deadline at t=690).
    await h.advance(100);
    h.pushFrame(3);
    await h.advance(0);

    // Frame 4 (t=200) and Frame 5 (t=400) carry an observation pointing back to Frame 3.
    await h.advance(100);
    const staleObs = {
      frame_id: "robot-frame-3",
      capture_sequence: 3,
      box: { x: 4, y: 6, width: 12, height: 10 },
      confidence: 0.88,
      state: "candidate" as const,
    };
    h.pushFrame(4, staleObs);
    await h.advance(0);
    expect(h.view.aiObservation).toEqual(staleObs);
    expect(robotCtx.strokeRect).toHaveBeenLastCalledWith(4, 6, 12, 10);

    await h.advance(200); // t=400
    h.pushFrame(5, staleObs); // Frame 5 deadline is t=990, still fresh long after t=690.
    await h.advance(0);
    expect(h.view.previewLive).toBe(true);
    expect(h.view.aiObservation).toEqual(staleObs);

    // Advance just before Frame 3's deadline (t=689): observation remains active.
    await h.advance(289);
    expect(h.view.aiObservation).toEqual(staleObs);

    // Cross Frame 3's display_deadline_ms (t=690): overlay clears even though Frame 5 is still live.
    const drawCallsBeforeExpiry = robotCtx.drawImage.mock.calls.length;
    await h.advance(1);
    expect(h.view.previewLive).toBe(true);
    expect(h.view.aiObservation).toBeNull();
    expect(h.view.aiInferenceRate).toBeNull();
    expect(robotCtx.drawImage.mock.calls.length).toBeGreaterThan(drawCallsBeforeExpiry);

    // Subsequent newer frame still carrying the expired observation keeps aiObservation cleared.
    const strokeCallsBeforeStaleRepeat = robotCtx.strokeRect.mock.calls.length;
    await h.advance(50); // t=740
    h.pushFrame(6, staleObs);
    await h.advance(0);
    expect(h.view.previewLive).toBe(true);
    expect(h.view.aiObservation).toBeNull();
    expect(robotCtx.strokeRect.mock.calls.length).toBe(strokeCallsBeforeStaleRepeat);

    // A fresh observation referencing Frame 6 renders normally again.
    const freshObs = {
      frame_id: "robot-frame-6",
      capture_sequence: 6,
      box: { x: 2, y: 3, width: 10, height: 8 },
      confidence: 0.91,
      state: "candidate" as const,
    };
    await h.advance(50);
    h.pushFrame(7, freshObs);
    await h.advance(0);
    expect(h.view.aiObservation).toEqual(freshObs);
    expect(robotCtx.strokeRect).toHaveBeenLastCalledWith(2, 3, 10, 8);
  } finally {
    h.workspace.dispose();
  }
});
