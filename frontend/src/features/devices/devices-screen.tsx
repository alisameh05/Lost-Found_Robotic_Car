"use client";

import { ArrowRight } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { PageHeader } from "@/components/layout/page-header";
import layout from "@/components/layout/support-page.module.css";
import { Button } from "@/components/ui/button";
import { LoadingState, Notice } from "@/components/ui/feedback";
import { DeletionNotice, recordsConnection, useEligibleSearchSetup, useRefreshRuntime, useRuntime, useRuntimeView } from "@/features/runtime";
import type { Component, ComponentName, ControlMode, FrontendProfile, Health } from "@/generated/api-v1";
import { localSearchPaths } from "@/lib/config";
import { searchSetupHref, supportHref, type SearchSetupContext } from "@/lib/search-setup-context";
import { InactiveInput, observedDevicePath, PathRow, ProximityAdvisory } from "./device-observations";
import styles from "./devices.module.css";
import { deviceReadinessView, modeLabels, type DeviceReadinessSummary } from "./readiness-summary";

const connectionAndMatchingComponents = new Set<Component["component"]>(["Command", "RobotVideo", "AI"]);

export function ReadinessNotice({ loading, disconnected, health, snapshotFailed, summary, mode, compact = false, profile }: {
  loading: boolean;
  disconnected?: boolean;
  health?: Health;
  snapshotFailed: boolean;
  summary: DeviceReadinessSummary;
  mode: ControlMode;
  compact?: boolean;
  profile?: FrontendProfile;
}) {
  if (loading) return <LoadingState label="Loading device readiness" announce={false} />;
  if (disconnected) return <Notice title="Backend unavailable" tone="danger">Connect the local application to see device observations.</Notice>;
  if (health?.initialization === "Starting" || health?.storage_integrity === "Reconciling") {
    return <Notice title="Initializing services" tone="warning">
      Checking availability. New searches remain unavailable while required services and devices initialize.
    </Notice>;
  }
  if (health?.initialization === "Failed" || health?.process_status === "Degraded" || health?.storage_integrity === "Unavailable") {
    return <Notice title="Device readiness degraded" tone="danger">
      {health.storage_integrity === "Unavailable"
        ? "Managed storage is unavailable. Restore storage access and retry readiness."
        : "The local application reported a service problem. Check the service and retry readiness."}
      {snapshotFailed && " The snapshot is unavailable. Showing the reported health observations."}
    </Notice>;
  }
  if (snapshotFailed || !health || summary.status === "Unknown") {
    return <Notice title={health || summary.status !== "Unknown" ? "Device readiness incomplete" : "Device readiness unavailable"} tone="danger">
      {snapshotFailed && health ? "The snapshot is unavailable. Showing the reported health observations."
        : "Some observations could not be retrieved. Check the local application and retry readiness."}
    </Notice>;
  }

  const label = modeLabels[mode];
  if (summary.awaitingSetup?.length) {
    // Idle with every hardware and service path Ready: workspace checks are waiting for Search Setup, not failing.
    return <Notice title={`${label} hardware ready`} tone="info">
      {compact ? "Open Search Setup to confirm the workspace checks."
        : <>All hardware and service paths report Ready. Open Search Setup for a Lost object and acquire control
          {" "}to confirm {summary.awaitingSetup.map((component) => observedDevicePath(component, profile).label).join(" and ")}.</>}
    </Notice>;
  }
  if (summary.status === "Unavailable") {
    const first = summary.unavailable[0];
    const workspaceOnly = summary.unavailable.every(
      (component) => component === "DisplayedRobotVideo" || component === "Workspace",
    );
    const detail = compact ? undefined : <>Check {summary.unavailable.map((component) => observedDevicePath(component, profile).label).join(", ")}.
      {" "}{observedDevicePath(first, profile).check}{workspaceOnly
        && " Hardware paths are Ready. Open Search Setup for a Lost object and acquire control to confirm workspace readiness."}</>;
    return <Notice title={`${label} requirements unavailable`} tone="danger">{detail}</Notice>;
  }
  if (summary.status === "Initializing") {
    return <Notice title={`${label} requirements initializing`} tone="warning">
      Wait for the required paths to finish initializing, then refresh readiness.
    </Notice>;
  }
  return <Notice title={`${label} requirements ready`} tone="success">
    {!compact && "All required paths report Ready. The search workspace checks Start and Resume eligibility separately."}
  </Notice>;
}

function PathList({ observations, profile, awaitingSetup }: {
  observations: Component[];
  profile?: FrontendProfile;
  awaitingSetup?: readonly ComponentName[];
}) {
  return <ul className={styles.paths}>{observations.map((observation) =>
    <PathRow key={observation.component} observation={observation} profile={profile}
      awaitingSetup={awaitingSetup?.includes(observation.component)} />)}</ul>;
}

export function DevicesScreen({ setup }: { setup?: SearchSetupContext }) {
  const view = useRuntimeView();
  const profile = view.recordsMode ? view.profile : undefined;
  const connection = view.recordsMode ? recordsConnection(view) : undefined;
  const { integrated, bleTerminal, bleTerminalCamera, localMatching, localGestures, localController, simulatedProximity } = localSearchPaths(profile);
  const runtimeState = useRuntime();
  const refresh = useRefreshRuntime();
  const { context, checking } = useEligibleSearchSetup(setup);
  const [inspectedMode, setInspectedMode] = useState<ControlMode>("Gestures");
  const setupMode = context?.mode ?? (checking ? setup?.mode : undefined);
  const { snapshot, active, activeModeUnavailable, mode, readiness, summary } = deviceReadinessView(view, setupMode ?? inspectedMode);
  const canRefresh = !view.disconnected && runtimeState;
  const deletion = view.recordsMode ? view.recordSnapshot?.retention.deletion : undefined;

  return (
    <div className={layout.page}>
      <PageHeader title="Devices" description={bleTerminalCamera
        ? "Serial Bluetooth Terminal (HC-05 BLE) · Live ESP32-CAM HTTP video (unqualified)"
        : bleTerminal
        ? "Serial Bluetooth Terminal (HC-05 BLE) · Unqualified direct F/B/L/R/S commands"
        : integrated
        ? "Offline YOLOE and local input devices · Recorded robot video and simulated commands"
        : localGestures
        ? "Local webcam gestures · Simulated robot video, commands, matching and controller"
        : localController
        ? "Selected USB DualShock 4 · Simulated robot video, commands, matching and gestures"
        : localMatching
        ? "Offline YOLOE · Simulated robot video, commands and input"
        : connection?.kind === "simulation"
        ? "Backend simulation · Scripted inputs, robot video, commands and matching"
        : "Check the paths required for the selected control mode."}
        actions={active ? (
          <div className={styles.mode}>
            <strong>{modeLabels[mode]}</strong>
            <p>Locked to active search · {snapshot?.runtime.effective_session_state ?? active.state}</p>
          </div>
        ) : activeModeUnavailable ? (
          <div className={styles.mode}>
            <strong>Active search · {view.health?.active_session_state}</strong>
            <p>Mode unavailable. Retry readiness to identify the locked mode.</p>
          </div>
        ) : setupMode ? (
          <div className={styles.mode}>
            <strong>{modeLabels[mode]}</strong>
            <p>{checking ? "Checking Search Setup" : "From Search Setup"}</p>
          </div>
        ) : !view.disconnected && (
          <div className={styles.mode}>
            <label htmlFor="readiness-mode">Readiness mode</label>
            <select id="readiness-mode" value={mode} onChange={(event) => setInspectedMode(
              event.target.value === "Controller" ? "Controller" : "Gestures",
            )}>
              <option value="Gestures">Gestures</option>
              <option value="Controller">Controller (PS4)</option>
            </select>
            <p>For inspection only</p>
          </div>
        )}
      />
      <div className={styles.noticeRow}>
        <div role="status">
          <ReadinessNotice loading={connection ? connection.kind === "connecting" && !view.health : view.loading}
            disconnected={view.disconnected || connection?.kind === "unreachable"} health={view.health}
            snapshotFailed={!!view.failedRead} summary={summary} mode={mode} profile={profile} />
        </div>
        {canRefresh && (
          <Button onClick={refresh} pending={view.loading}>
            {view.loading ? "Reading readiness" : view.failedRead || !view.health || view.health.process_status === "Degraded"
              ? "Retry readiness" : "Refresh readiness"}
          </Button>
        )}
      </div>
      {deletion && <div role="status"><DeletionNotice status={deletion} /></div>}
      <div className={layout.columns}>
        {activeModeUnavailable && readiness && (
          <section aria-labelledby="reported-readiness-title">
            <h2 id="reported-readiness-title">Reported readiness</h2>
            <PathList observations={readiness.components} profile={profile} />
          </section>
        )}
        {summary.selected && (
          <section aria-labelledby="required-title">
            <h2 id="required-title">Required for {modeLabels[mode]}</h2>
            <div className={styles.groups}>
              <div className={styles.selected}>
                <h3>Selected-mode input</h3>
                <PathList observations={[summary.selected]} profile={profile} />
              </div>
              <div>
                <h3>Shared connections and matching</h3>
                <PathList observations={summary.shared.filter(({ component }) => connectionAndMatchingComponents.has(component))}
                  profile={profile} />
              </div>
              <div>
                <h3>Shared application prerequisites</h3>
                <PathList observations={summary.shared.filter(({ component }) => !connectionAndMatchingComponents.has(component))}
                  awaitingSetup={summary.awaitingSetup} />
                <p className={styles.muted}>
                  Displayed robot video and Search workspace are workspace-scoped checks that turn Ready after opening Search Setup for a Lost object and acquiring control.
                </p>
              </div>
            </div>
          </section>
        )}
        <div className={styles.sideColumn}>
          {summary.inactive && (
            <section aria-labelledby="inactive-title">
              <h2 id="inactive-title">Inactive in this mode</h2>
              <InactiveInput input={summary.inactive} profile={profile} />
            </section>
          )}
          <ProximityAdvisory reading={snapshot?.proximity} simulated={simulatedProximity} />
          {active && <p className={styles.muted}>For recovery, return to the active search to acknowledge restored causes and select Resume explicitly.</p>}
        </div>
      </div>
      <nav aria-label="Device links" className={layout.footer}>
        <Link className="button button--secondary" href={supportHref("/control-guide", checking ? setup : context)}>Open Control Guide</Link>
        {context && <Link className="button button--primary" href={searchSetupHref(context)}>
          <ArrowRight size={18} aria-hidden="true" /> Return to Search Setup
        </Link>}
      </nav>
      {!view.disconnected && !view.recordsMode && <p className={layout.sample}>Sample device observations. No live device check.</p>}
    </div>
  );
}
