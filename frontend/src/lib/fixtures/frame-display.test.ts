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
  expect(present).toHaveBeenCalledExactlyOnceWith(first);
  expect(display.displayedFrame()).toBeNull();
  latestDecode.resolve(second);
  await Promise.resolve();
  expect(display.displayedFrame()).toEqual({ frame_id: "sample-robot-3", stream_epoch: metadata.stream_epoch });
  display.receive(frame(4));
  await Promise.resolve();
  expect(present).toHaveBeenLastCalledWith(third);
  expect(display.displayedFrame()).toEqual({ frame_id: "sample-robot-4", stream_epoch: metadata.stream_epoch });
  clock += fixtureProfile.capture_age_limit_ms;
  display.receive(frame(4));
  expect(display.displayedFrame()).toBeNull();
  expect(decode).toHaveBeenCalledTimes(3);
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
  expect(present).toHaveBeenCalledExactlyOnceWith(decodedImage);
  expect(changed).toHaveBeenLastCalledWith(true);
  expect(display.displayedFrame()).toEqual({ frame_id: "vga-robot-1", stream_epoch: vgaMeta.stream_epoch });
  display.reset();
});
