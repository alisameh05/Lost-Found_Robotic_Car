import {
  Bluetooth, Database, Gamepad2, Monitor, PanelsTopLeft, Radar, ScanSearch, Server, ShieldCheck, Video, Webcam,
} from "lucide-react";
import { Panel } from "@/components/layout/panel";
import { StatusBadge } from "@/components/ui/feedback";
import type { Component, ComponentName, ErrorCode, FrontendProfile, Proximity } from "@/generated/api-v1";
import { localSearchPaths } from "@/lib/config";
import styles from "./devices.module.css";

export const paths = {
  Backend: { label: "Backend service", icon: Server, check: "Check the local application service and wait for startup to finish." },
  Storage: { label: "Managed storage", icon: Database, check: "Wait for storage reconciliation. If it fails, restore storage access and check readiness again." },
  Command: { label: "Robot command connection", icon: Bluetooth, check: "Check the selected HC-05 and Uno configuration, firmware and command protocol." },
  RobotVideo: { label: "Robot camera", icon: Video, check: "Check that the camera stream is reachable on protected local Wi-Fi. Verify the selected ESP32-CAM configuration and firmware." },
  DisplayedRobotVideo: {
    label: "Displayed robot video",
    icon: Monitor,
    check: "Open Search Setup for a Lost object and acquire control to confirm fresh visible robot frames. This workspace-scoped check stays Unavailable until control is acquired and fresh frames draw.",
  },
  Webcam: { label: "Laptop webcam", icon: Webcam, check: "Check Windows camera access and close other software using the laptop webcam." },
  Controller: { label: "PS4 DualShock 4", icon: Gamepad2, check: "Check the configured connection and confirm that Windows recognizes the selected controller. Release the D-pad while reconnecting." },
  AI: { label: "Local matching service", icon: ScanSearch, check: "Wait for the local matching service to initialize. If it remains unavailable, check the local service and model installation." },
  Workspace: {
    label: "Search workspace",
    icon: PanelsTopLeft,
    check: "Open Search Setup or Live Search and acquire control, keeping the workspace usable, visible and focused. This workspace-scoped check stays Unavailable until control is acquired.",
  },
  QualificationProfile: { label: "Qualification profile", icon: ShieldCheck, check: "Check the qualification profile, evidence and interface manifests, then restart the disarmed backend." },
} satisfies Record<ComponentName, { label: string; icon: typeof Server; check: string }>;

const causes: Partial<Record<ErrorCode, string>> = {
  INITIALIZING: "This path is still being initialized.",
  STORAGE_UNAVAILABLE: "Managed storage is unavailable.",
  PROTOCOL_UNSUPPORTED: "The configured protocol is unsupported.",
  CAPABILITY_INVALID: "The application connection could not be verified.",
  CLIENT_INVALID: "The application connection could not be verified.",
};
const tones = { Ready: "success", Initializing: "warning", Unavailable: "danger" } as const;
const simulatedPaths: Partial<Record<ComponentName, { label: string; check: string }>> = {
  Command: { label: "Simulated robot commands", check: "Check the simulated command sink and local backend diagnostics." },
  RobotVideo: { label: "Simulated robot video", check: "Check the local backend and its camera sample." },
  Webcam: { label: "Simulated gesture input", check: "Check the gesture input supplied by the local backend simulation." },
  Controller: { label: "Simulated controller input", check: "Check the controller input supplied by the local backend simulation." },
  AI: { label: "Simulated matching", check: "Check the matching status reported by the local backend simulation." },
};

export function observedDevicePath(component: ComponentName, profile?: FrontendProfile) {
  const path = paths[component];
  if (profile?.evidence_kind !== "Fixture") return path;
  const sources = localSearchPaths(profile);
  if (component === "Command" && sources.bleTerminal) {
    return {
      ...path,
      label: "HC-05 BLE serial terminal",
      check: "Check that the paired HC-05 BLE module (FFE0/FFE1) is powered on and reachable in Windows Bluetooth.",
    };
  }
  if (component === "Webcam" && sources.localGestures) {
    return { ...path, check: "Check the selected Windows webcam, camera access, and the local Hand Landmarker installation." };
  }
  if (component === "Controller" && sources.bleTerminal) {
    return {
      ...path,
      check: "Connect one Sony DualShock 4 by USB data cable or Windows Bluetooth (or set LAF_CONTROLLER_SERIAL). Close DS4Windows or Steam Input if they hide the controller.",
    };
  }
  if (component === "Controller" && sources.localController) {
    return { ...path, check: "Connect the configured DualShock 4 by USB and check that Windows recognizes it." };
  }
  if (component === "RobotVideo" && sources.bleTerminalCamera) {
    return {
      ...path,
      label: "ESP32-CAM robot camera",
      check: "Check that the ESP32-CAM is powered on stable 5 V, connected to local Wi-Fi, and reachable at LAF_ROBOT_CAMERA_URL (/capture or :81/stream).",
    };
  }
  if (component === "RobotVideo" && sources.bleTerminal) {
    return {
      ...path,
      label: "Recorded robot video",
      check: "Check that the configured robot recording is valid and readable, or restart with the default fixture frame.",
    };
  }
  if (component === "RobotVideo" && sources.integrated) {
    return { ...path, label: "Recorded robot video", check: "Check that the configured robot recording is valid and readable, then restart the disarmed backend." };
  }
  if (component === "AI" && sources.localMatching) return path;
  return { ...path, ...simulatedPaths[component] };
}

export function localMatchingBlocker(observation: Component) {
  if (observation.status === "Initializing") return "Offline YOLOE is initializing.";
  if (observation.cause_codes.includes("MEDIA_UNAVAILABLE")) return "Check the local YOLOE checkpoint or saved reference.";
  if (observation.cause_codes.includes("PROTOCOL_UNSUPPORTED")) return "Check the pinned YOLOE runtime and worker protocol.";
  return "Offline YOLOE is unavailable. Check the backend diagnostics.";
}

export function PathRow({ observation, profile, awaitingSetup = false }: {
  observation: Component;
  profile?: FrontendProfile;
  /** An idle workspace-scoped check waiting for Search Setup rather than a failure. */
  awaitingSetup?: boolean;
}) {
  const { component, status, cause_codes } = observation;
  const { label, icon: Icon, check } = observedDevicePath(component, profile);
  const { localMatching } = localSearchPaths(profile);
  const explanations = new Set(cause_codes.map((code) => causes[code]).filter(Boolean));
  return (
    <li>
      <details>
        <summary>
          <span className={styles.pathName}><Icon size={18} aria-hidden="true" />{label}</span>
          {awaitingSetup
            ? <StatusBadge tone="info">Awaiting setup</StatusBadge>
            : <StatusBadge tone={tones[status]}>{status}</StatusBadge>}
        </summary>
        <div className={styles.troubleshooting}>
          {awaitingSetup ? <p>Not required until Search Setup. No search is active.</p>
            : localMatching && component === "AI" && status !== "Ready"
            ? <p>{localMatchingBlocker(observation)}</p>
            : [...explanations].map((explanation) => <p key={explanation}>{explanation}</p>)}
          <p>{check}</p>
        </div>
      </details>
    </li>
  );
}

export function InactiveInput({ input, profile }: { input: Component; profile?: FrontendProfile }) {
  const { label, icon: Icon } = observedDevicePath(input.component, profile);
  return (
    <Panel className={styles.sideCard}>
      <div className={styles.cardTitle}>
        <h3><Icon size={20} aria-hidden="true" />{label}</h3>
        <StatusBadge>{input.status}</StatusBadge>
      </div>
      <p>Only the selected input is required.</p>
    </Panel>
  );
}

export function ProximityAdvisory({ reading, simulated }: { reading?: Proximity; simulated?: boolean }) {
  const state = reading?.state;
  const label = state === "Clear" ? "Clear" : state === "Warning" ? "Warning" : state === "Unknown" ? "Unknown" : "Unavailable";
  const source = simulated ? "The simulation" : "The sensor";
  return (
    <section aria-labelledby="proximity-title">
      <h2 id="proximity-title">Advisory only</h2>
      <Panel className={styles.sideCard}>
        <div className={styles.cardTitle}>
          <h3><Radar size={20} aria-hidden="true" />{simulated ? "Simulated proximity" : "Proximity sensor"}</h3>
          <StatusBadge tone={state === "Clear" ? "success" : "warning"}>{label}</StatusBadge>
        </div>
        {state === "Clear" && <p>{source} reported a valid clear reading.</p>}
        {state === "Warning" && <p>{source} reported a nearby obstacle.</p>}
        {state === "Unknown" && <p>{simulated ? "No valid current simulated reading." : "No valid current reading. Check sensor availability."}</p>}
        {!state && <p>Proximity feedback is unavailable.</p>}
        {reading?.distance_mm != null && <p>Distance {reading.distance_mm} mm</p>}
        {state === "Unknown" && reading?.warning_latched && <p>The previous warning remains active until a valid clear reading.</p>}
      </Panel>
      <p className={styles.muted}>Proximity feedback is for the operator’s awareness only.</p>
    </section>
  );
}
