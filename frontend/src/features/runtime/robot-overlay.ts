import type { AiObservation, FrameMetadata, FrontendProfile } from "@/generated/api-v1";

export type RobotOverlayReport = {
  cameraFps?: number | null;
  aiInferenceRate?: number | null;
  aiObservation?: AiObservation | null;
};

const MAX_FRAME_DEADLINES = 128;

function rememberBounded<Key, Value>(map: Map<Key, Value>, key: Key, value: Value, limit: number) {
  if (map.has(key)) map.delete(key);
  map.set(key, value);
  while (map.size > limit) {
    const oldest = map.keys().next().value;
    if (oldest === undefined) break;
    map.delete(oldest);
  }
}

export function drawAiAnnotation(
  drawing: CanvasRenderingContext2D,
  obs: AiObservation,
  width: number,
  height: number,
): boolean {
  if (obs.state === "searching" || obs.box === null || obs.confidence === null) return false;
  const { box, confidence } = obs;
  const suppressed = obs.state === "suppressed";
  const lineWidth = Math.max(2, Math.round(Math.min(width, height) / 180));
  const fontSize = Math.max(12, Math.round(Math.min(width, height) / 28));
  const label = `Advisory · ${Math.round(confidence * 100)}%${suppressed ? " · Suppressed" : ""}`;
  drawing.save();
  drawing.lineWidth = lineWidth;
  drawing.strokeStyle = suppressed ? "#f59e0b" : "#14b8a6";
  if (suppressed && typeof drawing.setLineDash === "function") drawing.setLineDash([6, 4]);
  drawing.strokeRect(box.x, box.y, box.width, box.height);
  if (typeof drawing.setLineDash === "function") drawing.setLineDash([]);
  drawing.font = `600 ${fontSize}px sans-serif`;
  drawing.textBaseline = "top";
  const textWidth = typeof drawing.measureText === "function"
    ? drawing.measureText(label).width
    : label.length * fontSize * 0.6;
  const padX = 6;
  const padY = 3;
  const badgeW = Math.min(width, textWidth + padX * 2);
  const badgeH = fontSize + padY * 2;
  const badgeX = Math.max(0, Math.min(width - badgeW, box.x));
  const badgeY = box.y >= badgeH + 2 ? box.y - badgeH - 2 : Math.min(Math.max(0, height - badgeH), box.y + 2);
  drawing.fillStyle = suppressed ? "rgba(180, 83, 9, 0.92)" : "rgba(15, 118, 110, 0.92)";
  drawing.fillRect(badgeX, badgeY, badgeW, badgeH);
  drawing.fillStyle = "#ffffff";
  drawing.fillText(label, badgeX + padX, badgeY + padY);
  drawing.restore();
  return true;
}

export function createRobotOverlay({
  canvas,
  profile,
  monotonic,
  isSearchActive,
  report,
}: {
  canvas: HTMLCanvasElement;
  profile: FrontendProfile;
  monotonic: () => number;
  isSearchActive: () => boolean;
  report(changes: RobotOverlayReport): void;
}) {
  const cleanCanvas = document.createElement("canvas");
  let hasCleanFrame = false;
  let overlayDrawn = false;
  let cameraSamples: Array<{ seq: number; atMs: number }> = [];
  let aiSamples: number[] = [];
  let lastAiFrameId: string | undefined;
  let observationTimer: ReturnType<typeof setTimeout> | undefined;
  const deadlinesByFrameId = new Map<string, number>();
  const deadlinesBySeq = new Map<number, number>();

  function cancelObservationTimer() {
    clearTimeout(observationTimer);
    observationTimer = undefined;
  }

  function drawCleanFrame() {
    if (!hasCleanFrame) return;
    const drawing = canvas.getContext("2d", { alpha: false });
    if (!drawing || drawing.isContextLost()) return;
    drawing.drawImage(cleanCanvas, 0, 0);
  }

  function resetAiState(restoreClean: boolean) {
    cancelObservationTimer();
    if (overlayDrawn) {
      if (restoreClean) drawCleanFrame();
      overlayDrawn = false;
    }
    aiSamples = [];
    lastAiFrameId = undefined;
  }

  function clearOverlay() {
    resetAiState(true);
    report({ aiObservation: null, aiInferenceRate: null });
  }

  function resetStream(clearSurface = false) {
    cameraSamples = [];
    hasCleanFrame = false;
    deadlinesByFrameId.clear();
    deadlinesBySeq.clear();
    resetAiState(false);
    if (clearSurface) {
      canvas.getContext("2d")?.clearRect(0, 0, canvas.width, canvas.height);
    }
    report({ cameraFps: null, aiInferenceRate: null, aiObservation: null });
  }

  function recordFrameDeadline(metadata: FrameMetadata, expiresAtMs: number) {
    rememberBounded(deadlinesByFrameId, metadata.frame_id, expiresAtMs, MAX_FRAME_DEADLINES);
    rememberBounded(deadlinesBySeq, metadata.capture_seq, expiresAtMs, MAX_FRAME_DEADLINES);
  }

  function resolveObservationDeadline(obs: AiObservation, fallbackDeadline: number): number {
    const byId = deadlinesByFrameId.get(obs.frame_id);
    if (byId !== undefined) return byId;
    const bySeq = deadlinesBySeq.get(obs.capture_sequence);
    if (bySeq !== undefined) return bySeq;
    return fallbackDeadline;
  }

  function scheduleObservationExpiry(deadlineMs: number, nowMs: number) {
    cancelObservationTimer();
    const remaining = deadlineMs - nowMs;
    if (remaining <= 0) {
      clearOverlay();
      return;
    }
    observationTimer = setTimeout(() => {
      observationTimer = undefined;
      clearOverlay();
    }, Math.ceil(remaining));
  }

  function recordCameraRate(metadata: FrameMetadata): number | null {
    const atMs = metadata.source_capture_us / 1000;
    cameraSamples.push({ seq: metadata.capture_seq, atMs });
    while (cameraSamples.length > 2 && (cameraSamples.length > 20 || atMs - cameraSamples[0].atMs > 2_000)) {
      cameraSamples.shift();
    }
    if (cameraSamples.length < 2) return null;
    const first = cameraSamples[0];
    const last = cameraSamples[cameraSamples.length - 1];
    const deltaMs = last.atMs - first.atMs;
    if (deltaMs <= 0 || last.seq <= first.seq) return null;
    return Math.round(((last.seq - first.seq) * 1000 / deltaMs) * 10) / 10;
  }

  function recordAiRate(obs: AiObservation | null, nowMs: number): number | null {
    if (!obs || !isSearchActive()) {
      aiSamples = [];
      lastAiFrameId = undefined;
      return null;
    }
    if (obs.frame_id !== lastAiFrameId) {
      lastAiFrameId = obs.frame_id;
      aiSamples.push(nowMs);
      while (aiSamples.length > 2 && (aiSamples.length > 20 || nowMs - aiSamples[0] > 3_000)) {
        aiSamples.shift();
      }
    }
    if (aiSamples.length < 2) return null;
    const deltaMs = aiSamples[aiSamples.length - 1] - aiSamples[0];
    if (deltaMs <= 0) return null;
    return Math.round(((aiSamples.length - 1) * 1000 / deltaMs) * 10) / 10;
  }

  function presentFrame(
    drawing: CanvasRenderingContext2D,
    image: CanvasImageSource & { width: number; height: number },
    metadata: FrameMetadata,
  ) {
    if (cleanCanvas.width !== image.width) cleanCanvas.width = image.width;
    if (cleanCanvas.height !== image.height) cleanCanvas.height = image.height;
    const cleanCtx = cleanCanvas.getContext("2d", { alpha: false });
    if (cleanCtx && !cleanCtx.isContextLost()) {
      cleanCtx.drawImage(image, 0, 0);
      hasCleanFrame = true;
    }
    drawing.drawImage(image, 0, 0);

    const nowMs = monotonic();
    const candidateObs = isSearchActive() ? (metadata.ai_observation ?? null) : null;
    let activeObs: AiObservation | null = null;
    cancelObservationTimer();
    if (candidateObs) {
      const currentFrameDeadline =
        deadlinesByFrameId.get(metadata.frame_id) ??
        deadlinesBySeq.get(metadata.capture_seq) ??
        nowMs + Math.min(profile.capture_age_limit_ms, profile.display_deadline_ms);
      const obsDeadline = resolveObservationDeadline(candidateObs, currentFrameDeadline);
      if (obsDeadline > nowMs) {
        activeObs = candidateObs;
        scheduleObservationExpiry(obsDeadline, nowMs);
      }
    }

    overlayDrawn = activeObs ? drawAiAnnotation(drawing, activeObs, image.width, image.height) : false;
    const cameraFps = recordCameraRate(metadata);
    const aiInferenceRate = recordAiRate(activeObs, nowMs);
    report({ cameraFps, aiInferenceRate, aiObservation: activeObs });
  }

  return {
    recordFrameDeadline,
    presentFrame,
    clearOverlay,
    resetStream,
  };
}
