import { PHASE_06_PROFILE } from "@/lib/config";
import type { RuntimeView } from "./projection";

export function recordsConnection({ connected, loading, health, failedRead, profile }: RuntimeView) {
  if (health?.storage_integrity === "Unavailable" ||
      (failedRead?.kind === "api-error" && failedRead.error.code === "STORAGE_UNAVAILABLE")) {
    return { kind: "storage-unavailable", label: "Local records storage unavailable" } as const;
  }
  if (connected) {
    if (!profile) return { kind: "disarmed", label: "Records connected · Search unavailable" } as const;
    if (profile.evidence_kind === "Device") return { kind: "device", label: "Device mode" } as const;
    return {
      kind: "simulation",
      label: profile.profile_id === PHASE_06_PROFILE ? "Fixture mode · Backend simulation" : "Backend simulation",
    } as const;
  }
  if (health?.initialization === "Starting" || (loading && !failedRead)) {
    return { kind: "connecting", label: "Connecting to local records" } as const;
  }
  if (health || failedRead?.kind === "api-error") {
    return { kind: "records-unavailable", label: "Local records unavailable" } as const;
  }
  return { kind: "unreachable", label: "Local backend unreachable" } as const;
}
