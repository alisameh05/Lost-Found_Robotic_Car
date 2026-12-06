import { expect, test, vi } from "vitest";
import { openFrameDisplay, parseFrameEnvelope } from "../frame-display";
import { fixtureProfile, sampleTime } from "./samples";
import { encodeFrame, frameVector, invalidFrameVectors } from "./vectors";

const sample = frameVector("robot", fixtureProfile)!;
const { metadata, jpeg } = parseFrameEnvelope(sample, fixtureProfile, "robot")!;
const frame = (sequence: number) => encodeFrame({ ...metadata, capture_seq: sequence,
  frame_id: `sample-robot-${sequence}`, source_capture_us: sequence * 1000 }, jpeg);

test("checks envelope and JPEG dimensions before decode and exact dimensions after decode", async () => {
  const present = vi.fn(() => true);
  const wrongSize = { width: 1, height: metadata.height, close: vi.fn() };
  const decode = vi.fn(async () => wrongSize);
  const display = openFrameDisplay({ profile: fixtureProfile, source: "robot", serverTime: () => sampleTime,
    monotonic: () => 0, decode, present, changed() {}, epochChanged() {} });
  const { oversizedMessage, oversizedDimensions, malformedUtf8, duplicateKey, mismatchedDimensions, corruptJpeg } = invalidFrameVectors();
  for (const invalid of [oversizedMessage, oversizedDimensions, malformedUtf8, duplicateKey, mismatchedDimensions, corruptJpeg,
    frameVector("webcam", fixtureProfile)!]) display.receive(invalid);
  expect(decode).not.toHaveBeenCalled();
  display.receive(sample);
  await Promise.resolve();
  expect(wrongSize.close).toHaveBeenCalledOnce();
  expect(present).not.toHaveBeenCalled();
  expect(display.displayedFrame()).toBeNull();
  display.reset();
});

test("acknowledges the latest successfully drawn image and rejects duplicate acquisition freshness", async () => {
  let clock = 0;
  const decoded = () => ({ width: metadata.width, height: metadata.height, close: vi.fn() });
  const first = decoded();
  const second = decoded();
  const third = decoded();
  const firstDecode = Promise.withResolvers<typeof first>();
  const latestDecode = Promise.withResolvers<typeof second>();
  const decode = vi.fn().mockReturnValueOnce(firstDecode.promise).mockReturnValueOnce(latestDecode.promise).mockResolvedValueOnce(third);
  const present = vi.fn().mockReturnValueOnce(false).mockReturnValue(true);
  const display = openFrameDisplay({ profile: fixtureProfile, source: "robot", serverTime: () => sampleTime + clock,
    monotonic: () => clock, decode, present, changed() {}, epochChanged() {} });
  display.receive(frame(1));
  display.receive(frame(2));
  display.receive(frame(3));
  expect(decode).toHaveBeenCalledOnce();
  expect(display.displayedFrame()).toBeNull();
  firstDecode.resolve(first);
  await Promise.resolve();
  await Promise.resolve();
  expect(first.close).toHaveBeenCalledOnce();
  expect(present).toHaveBeenCalledExactlyOnceWith(first, expect.objectContaining({ frame_id: "sample-robot-1" }));
  expect(display.displayedFrame()).toBeNull();
  latestDecode.resolve(second);
  await Promise.resolve();
  expect(display.displayedFrame()).toEqual({ frame_id: "sample-robot-3", stream_epoch: metadata.stream_epoch });
  display.receive(frame(4));
  await Promise.resolve();
  expect(present).toHaveBeenLastCalledWith(third, expect.objectContaining({ frame_id: "sample-robot-4" }));
  expect(display.displayedFrame()).toEqual({ frame_id: "sample-robot-4", stream_epoch: metadata.stream_epoch });
  clock += fixtureProfile.capture_age_limit_ms;
  display.receive(frame(4));
  expect(display.displayedFrame()).toBeNull();
  expect(decode).toHaveBeenCalledTimes(3);
  display.reset();
});

test("accepts nested ai_observation keys while rejecting duplicate sibling keys and malformed observations", () => {
  const searching = encodeFrame({
    ...metadata,
    ai_observation: { frame_id: metadata.frame_id, capture_sequence: 1, box: null, confidence: null, state: "searching" },
  }, jpeg);
  const candidate = encodeFrame({
    ...metadata,
    ai_observation: {
      frame_id: metadata.frame_id, capture_sequence: 1,
      box: { x: 2, y: 3, width: metadata.width - 2, height: metadata.height - 3 }, confidence: 0.85, state: "candidate",
    },
  }, jpeg);
  const suppressed = encodeFrame({
    ...metadata,
    ai_observation: {
      frame_id: metadata.frame_id, capture_sequence: 1,
      box: { x: 0, y: 0, width: 4, height: 4 }, confidence: 0, state: "suppressed",
    },
  }, jpeg);

  expect(parseFrameEnvelope(searching, fixtureProfile, "robot")?.metadata.ai_observation?.state).toBe("searching");
  expect(parseFrameEnvelope(candidate, fixtureProfile, "robot")?.metadata.ai_observation?.state).toBe("candidate");
  expect(parseFrameEnvelope(suppressed, fixtureProfile, "robot")?.metadata.ai_observation?.state).toBe("suppressed");
  expect(parseFrameEnvelope(encodeFrame({ ...metadata, ai_observation: null }, jpeg), fixtureProfile, "robot")?.metadata.ai_observation).toBeNull();

  const nestedDuplicate = JSON.stringify({
    ...metadata,
    ai_observation: { frame_id: metadata.frame_id, capture_sequence: 1, box: null, confidence: null, state: "searching" },
  }).replace('"state":"searching"', '"state":"searching","state":"candidate"');
  expect(parseFrameEnvelope(encodeFrame(nestedDuplicate, jpeg), fixtureProfile, "robot")).toBeNull();

  const malformed = [
    { ...metadata, ai_observation: { frame_id: metadata.frame_id, capture_sequence: 1, box: null, confidence: null, state: "searching", extra: 1 } },
    { ...metadata, ai_observation: { frame_id: metadata.frame_id, capture_sequence: 1, box: null, confidence: null, state: "other" } },
    { ...metadata, ai_observation: { frame_id: metadata.frame_id, capture_sequence: 1, box: { x: 0, y: 0, width: 2, height: 2 }, confidence: 0.5, state: "searching" } },
    { ...metadata, ai_observation: { frame_id: metadata.frame_id, capture_sequence: 1, box: null, confidence: 0.5, state: "candidate" } },
    { ...metadata, ai_observation: { frame_id: metadata.frame_id, capture_sequence: 1, box: { x: 0, y: 0, width: 2, height: 2 }, confidence: null, state: "suppressed" } },
    { ...metadata, ai_observation: { frame_id: metadata.frame_id, capture_sequence: 1, box: { x: 1, y: 0, width: metadata.width, height: 2 }, confidence: 0.5, state: "candidate" } },
    { ...metadata, ai_observation: { frame_id: metadata.frame_id, capture_sequence: 1, box: { x: 0, y: 1, width: 2, height: metadata.height }, confidence: 0.5, state: "candidate" } },
    { ...metadata, ai_observation: { frame_id: metadata.frame_id, capture_sequence: 1, box: { x: 0, y: 0, width: 2, height: 2 }, confidence: 1.05, state: "candidate" } },
    { ...metadata, ai_observation: { frame_id: metadata.frame_id, capture_sequence: 1, box: { x: 0, y: 0, width: 2, height: 2 }, confidence: -0.1, state: "suppressed" } },
  ];
  for (const item of malformed) {
    expect(parseFrameEnvelope(encodeFrame(item, jpeg), fixtureProfile, "robot")).toBeNull();
  }
});

test("invokes expired when the displayed frame passes its display deadline", async () => {
  let clock = 0;
  const decoded = { width: metadata.width, height: metadata.height, close: vi.fn() };
  const expired = vi.fn();
  const present = vi.fn(() => true);
  const display = openFrameDisplay({
    profile: fixtureProfile, source: "robot", serverTime: () => sampleTime + clock,
    monotonic: () => clock, decode: async () => decoded, present, changed() {}, epochChanged() {}, expired,
  });
  display.receive(frame(1));
  await Promise.resolve();
  expect(present).toHaveBeenCalledOnce();
  expect(expired).not.toHaveBeenCalled();
  clock += fixtureProfile.display_deadline_ms;
  expect(display.displayedFrame()).toBeNull();
  expect(expired).toHaveBeenCalledOnce();
  display.reset();
});

test("parses and presents 640x480 VGA robot frames within the VGA profile", async () => {
  const vgaProfile = {
    ...fixtureProfile,
    profile_id: "ble-terminal-camera-v1",
    max_header_bytes: 2048,
    max_frame_bytes: 131_072,
    max_frame_width: 640,
    max_frame_height: 480,
    max_frame_pixels: 307_200,
    display_deadline_ms: 1200,
    capture_age_limit_ms: 1500,
  };
  const vgaBytes = new Uint8Array(jpeg);
  const sof = vgaBytes.findIndex((_, i) => i + 8 < vgaBytes.length && vgaBytes[i] === 0xff && vgaBytes[i + 1] === 0xc0);
  expect(sof).toBeGreaterThan(-1);
  const view = new DataView(vgaBytes.buffer, vgaBytes.byteOffset, vgaBytes.byteLength);
  view.setUint16(sof + 5, 480);
  view.setUint16(sof + 7, 640);

  const vgaMeta = { ...metadata, width: 640, height: 480, frame_id: "vga-robot-1", capture_seq: 1 };
  const envelope = encodeFrame(vgaMeta, vgaBytes);

  expect(parseFrameEnvelope(envelope, fixtureProfile, "robot")).toBeNull();
  const parsed = parseFrameEnvelope(envelope, vgaProfile, "robot");
  expect(parsed).not.toBeNull();
  expect(parsed!.metadata.width).toBe(640);
  expect(parsed!.metadata.height).toBe(480);

  const decodedImage = { width: 640, height: 480, close: vi.fn() };
  const decode = vi.fn(async () => decodedImage);
  const present = vi.fn(() => true);
  const changed = vi.fn();
  const display = openFrameDisplay({
    profile: vgaProfile,
    source: "robot",
    serverTime: () => sampleTime,
    monotonic: () => 0,
    decode,
    present,
    changed,
    epochChanged() {},
  });

  display.receive(envelope);
  await Promise.resolve();
  expect(decode).toHaveBeenCalledOnce();
  expect(present).toHaveBeenCalledExactlyOnceWith(decodedImage, expect.objectContaining({ frame_id: "vga-robot-1" }));
  expect(changed).toHaveBeenLastCalledWith(true);
  expect(display.displayedFrame()).toEqual({ frame_id: "vga-robot-1", stream_epoch: vgaMeta.stream_epoch });
  display.reset();
});
