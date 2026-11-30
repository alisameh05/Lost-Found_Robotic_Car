// @vitest-environment jsdom

import { expect, test, vi } from "vitest";
import { createFixtureHarness } from "@/lib/create-transport";
import type { ApplicationTransport } from "@/lib/transport";
import { openRuntimeProjection } from "./projection";

test("keeps the live workspace mounted when an HTTP snapshot is temporarily unavailable", async ({ onTestFinished }) => {
  vi.stubGlobal("ResizeObserver", class {
    observe() {}
    disconnect() {}
  });
  const harness = await createFixtureHarness();
  const { transport } = harness.open("acknowledged");
  const snapshots = vi.spyOn(transport, "snapshot");
  const canvasContext = vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
  const runtime = openRuntimeProjection(transport, true);
  onTestFinished(() => {
    runtime.dispose();
    snapshots.mockRestore();
    canvasContext.mockRestore();
    vi.unstubAllGlobals();
  });
  await runtime.refresh();
  const session = runtime.getView().snapshot?.active_session;
  if (!session) throw new Error("Expected the fixture to have a paused search");

  const host = document.createElement("div");
  const unmount = runtime.mountWorkspace(host, undefined, session.id);
  await vi.waitFor(() => expect(runtime.getView().workspace?.eventsLive).toBe(true));
  const unsubscribe = runtime.subscribe(() => {
    if (runtime.getView().snapshot?.active_session?.id !== session.id) {
      unsubscribe();
      unmount();
    }
  });
  onTestFinished(unsubscribe);

  const transientFailures: Awaited<ReturnType<ApplicationTransport["snapshot"]>>[] = [
    { kind: "unavailable" },
    { kind: "api-error", status: 503, error: { code: "NOT_READY", message: "Retry shortly.", retryable: true } },
  ];
  for (const failure of transientFailures) {
    snapshots.mockResolvedValueOnce(failure);
    await runtime.refresh();
    expect(runtime.getView().snapshot?.active_session).toEqual(session);
    expect(runtime.getView().workspace?.eventsLive).toBe(true);
  }
});
