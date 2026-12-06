import asyncio
import json
import math
from io import BytesIO
from time import perf_counter

import pytest
from PIL import Image

from backend.app import simulation
from backend.app.esp32_http_camera import (
    Esp32HttpCameraLink,
    HttpCameraFault,
    parse_robot_camera_url,
)
from backend.app.simulation import BLE_TERMINAL_CAMERA_PROFILE_NAME, load_simulation, validate_jpeg_header

BOOT_ID_A = "0123456789abcdef0123456789abcdef"
BOOT_ID_B = "fedcba9876543210fedcba9876543210"


def _clock_response_bytes(raw_req: bytes, boot_id: str = BOOT_ID_A, cam_us: int | None = None) -> bytes:
    headers: dict[str, str] = {}
    for line in raw_req.split(b"\r\n")[1:-2]:
        k, _, v = line.partition(b":")
        headers[k.decode("ascii").lower()] = v.decode("ascii").strip()
    now_us = int(perf_counter() * 1_000_000) if cam_us is None else cam_us
    body = json.dumps({
        "boot_id": boot_id,
        "camera_rx_us": now_us,
        "camera_tx_us": now_us,
    }).encode("utf-8")
    return (
        "HTTP/1.1 200 OK\r\n"
        "Content-Type: application/json\r\n"
        "Cache-Control: no-store\r\n"
        f"X-LAF-Boot-Id: {boot_id}\r\n"
        f"X-LAF-Clock-Rx-Us: {now_us}\r\n"
        f"X-LAF-Clock-Tx-Us: {now_us}\r\n"
        f"X-LAF-Request: {headers['x-laf-request']}\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    ).encode("ascii") + body


def jpeg_bytes(size: tuple[int, int] = (320, 240), color: str = "navy") -> bytes:
    with Image.new("RGB", size, color) as image, BytesIO() as out:
        image.save(out, format="JPEG")
        return out.getvalue()


def test_profile_loads_with_wifi_realistic_bounds() -> None:
    sim = load_simulation(BLE_TERMINAL_CAMERA_PROFILE_NAME)
    assert sim is not None
    assert sim.profile.values["profile_id"] == "ble-terminal-camera-v1"
    assert sim.profile.values["evidence_kind"] == "Fixture"
    assert sim.profile.bound("display_deadline_ms") == 1200
    assert sim.profile.bound("capture_age_limit_ms") == 1500
    assert sim.adapter.observe(1.0).robot is None


@pytest.mark.parametrize("url", [
    "http://192.168.1.50:81/stream",
    "http://192.168.4.1/capture",
    "http://10.0.0.12/capture",
    "http://172.16.5.9:8080/stream?fps=10",
    "http://172.31.255.2/capture",
    "http://169.254.1.10/capture",
    "http://127.0.0.1:81/stream",
    "http://esp32cam.local:81/stream",
    "http://my-cam.local/capture",
])
def test_parse_robot_camera_url_accepts_local_http_targets(url: str) -> None:
    target = parse_robot_camera_url(url)
    assert target.url.startswith("http://")
    assert target.port >= 1


@pytest.mark.parametrize("url", [
    "",
    "   ",
    "https://192.168.1.50/stream",
    "rtsp://192.168.1.50/stream",
    "file:///tmp/frame.jpg",
    "http://user:pass@192.168.1.50/stream",
    "http://user@192.168.1.50/stream",
    "http://192.168.1.50/stream#fragment",
    "http://192.168.1.50/stream#",
    "http://192.168.1.50/stream\n",
    "http://192.168.1.50/st ream",
    "http://",
    "http:///stream",
    "http://8.8.8.8/stream",
    "http://1.1.1.1/capture",
    "http://172.32.0.1/stream",
    "http://100.64.0.1/stream",
    "http://0.0.0.0/stream",
    "http://example.com/stream",
    "http://localhost/stream",
    "http://[::1]:81/stream",
    "http://192.168.1.50:99999/stream",
])
def test_parse_robot_camera_url_rejects_unsafe_targets(url: str) -> None:
    with pytest.raises(ValueError):
        parse_robot_camera_url(url)


def test_http_camera_capture_mode_ingests_and_paces_frames() -> None:
    sim = load_simulation(BLE_TERMINAL_CAMERA_PROFILE_NAME)
    assert sim is not None
    sample_jpeg = jpeg_bytes()
    requests: list[bytes] = []
    seq = 0

    async def exercise() -> None:
        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            nonlocal seq
            req = await reader.readuntil(b"\r\n\r\n")
            if req.startswith(b"GET /clock "):
                writer.write(_clock_response_bytes(req))
            else:
                requests.append(req)
                seq += 1
                now_us = int(perf_counter() * 1_000_000)
                header = (
                    "HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\n"
                    f"Content-Length: {len(sample_jpeg)}\r\nCache-Control: no-store\r\n"
                    f"X-LAF-Boot-Id: {BOOT_ID_A}\r\n"
                    f"X-LAF-Capture-Seq: {seq}\r\n"
                    f"X-LAF-Capture-Us: {now_us}\r\n\r\n"
                ).encode("ascii")
                writer.write(header + sample_jpeg)
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            link = Esp32HttpCameraLink(
                sim.profile,
                parse_robot_camera_url(f"http://127.0.0.1:{port}/capture"),
                perf_counter,
                lambda: 1_800_000_000_000,
            )
            try:
                assert await link.synchronize() is False
                first = await link.capture()
                started_second = perf_counter()
                second = await link.capture()
                elapsed = perf_counter() - started_second
            finally:
                await link.close()

            assert len(requests) == 2
            assert requests[0].startswith(b"GET /capture HTTP/1.1\r\n")
            assert first.width == 320 and first.height == 240
            assert first.jpeg == sample_jpeg
            assert first.received_at_ms == 1_800_000_000_000
            assert first.sequence == 1
            assert second.sequence == 2
            assert second.stream_epoch == first.stream_epoch
            assert second.clock_epoch == first.clock_epoch == BOOT_ID_A
            assert second.source_us > first.source_us
            assert elapsed >= 0.04

    asyncio.run(exercise())


@pytest.mark.parametrize("with_content_length", [True, False])
def test_http_camera_unchunked_mjpeg_stream(with_content_length: bool) -> None:
    sim = load_simulation(BLE_TERMINAL_CAMERA_PROFILE_NAME)
    assert sim is not None
    frame1 = jpeg_bytes(color="red")
    frame2 = jpeg_bytes(color="green")

    async def exercise() -> None:
        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            req = await reader.readuntil(b"\r\n\r\n")
            if req.startswith(b"GET /clock "):
                writer.write(_clock_response_bytes(req))
                await writer.drain()
            else:
                writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary="--frame"\r\n\r\n')
                for idx, frame in enumerate((frame1, frame2), start=1):
                    now_us = int(perf_counter() * 1_000_000)
                    part_header = (
                        "Content-Type: image/jpeg\r\n"
                        f"X-LAF-Boot-Id: {BOOT_ID_A}\r\n"
                        f"X-LAF-Capture-Seq: {idx}\r\n"
                        f"X-LAF-Capture-Us: {now_us}\r\n"
                    ).encode("ascii")
                    if with_content_length:
                        part_header += f"Content-Length: {len(frame)}\r\n".encode("ascii")
                    writer.write(b"--frame\r\n" + part_header + b"\r\n" + frame + b"\r\n")
                    await writer.drain()
                    await asyncio.sleep(0.01)
                writer.write(b"--frame--\r\n")
                await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            link = Esp32HttpCameraLink(
                sim.profile,
                parse_robot_camera_url(f"http://127.0.0.1:{port}/stream"),
                perf_counter,
                lambda: 1_800_000_000_000,
            )
            try:
                assert await link.synchronize() is False
                c1 = await link.capture()
                c2 = await link.capture()
                with pytest.raises(HttpCameraFault):
                    await link.capture()
            finally:
                await link.close()

            assert c1.jpeg == frame1
            assert c2.jpeg == frame2
            assert c1.stream_epoch == c2.stream_epoch
            assert (c1.sequence, c2.sequence) == (1, 2)
            assert c2.source_us > c1.source_us

    asyncio.run(exercise())


def test_http_camera_chunked_espressif_mjpeg_stream() -> None:
    sim = load_simulation(BLE_TERMINAL_CAMERA_PROFILE_NAME)
    assert sim is not None
    frame1 = jpeg_bytes(color="blue")
    frame2 = jpeg_bytes(color="yellow")
    boundary = "123456789000000000000987654321"

    def send_chunk(writer: asyncio.StreamWriter, payload: bytes) -> None:
        writer.write(f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n")

    async def exercise() -> None:
        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            req = await reader.readuntil(b"\r\n\r\n")
            if req.startswith(b"GET /clock "):
                writer.write(_clock_response_bytes(req))
                await writer.drain()
            else:
                writer.write(
                    f"HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace;boundary={boundary}\r\n"
                    "Transfer-Encoding: chunked\r\nCache-Control: no-store\r\n\r\n".encode("ascii")
                )
                for idx, frame in enumerate((frame1, frame2), start=1):
                    now_us = int(perf_counter() * 1_000_000)
                    send_chunk(writer, f"\r\n--{boundary}\r\n".encode("ascii"))
                    send_chunk(
                        writer,
                        (
                            f"Content-Type: image/jpeg\r\nContent-Length: {len(frame)}\r\n"
                            f"X-LAF-Boot-Id: {BOOT_ID_A}\r\n"
                            f"X-LAF-Capture-Seq: {idx}\r\n"
                            f"X-LAF-Capture-Us: {now_us}\r\n"
                            f"X-Timestamp: 10.{idx:06d}\r\n\r\n"
                        ).encode("ascii"),
                    )
                    send_chunk(writer, frame)
                    await writer.drain()
                    await asyncio.sleep(0.01)
                writer.write(b"0\r\n\r\n")
                await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            link = Esp32HttpCameraLink(
                sim.profile,
                parse_robot_camera_url(f"http://127.0.0.1:{port}/stream"),
                perf_counter,
                lambda: 1_800_000_000_000,
            )
            try:
                assert await link.synchronize() is False
                c1 = await link.capture()
                c2 = await link.capture()
                assert c1.jpeg == frame1
                assert c2.jpeg == frame2
                assert c1.stream_epoch == c2.stream_epoch
            finally:
                await link.close()

    asyncio.run(exercise())


@pytest.mark.parametrize("scenario, expected_incompatible", [
    ("redirect", True),
    ("not_found", True),
    ("server_error", False),
    ("html", True),
    ("corrupt_jpeg", False),
    ("truncated_jpeg", False),
    ("oversized_jpeg", False),
])
def test_http_camera_rejects_faulty_responses(scenario: str, expected_incompatible: bool) -> None:
    sim = load_simulation(BLE_TERMINAL_CAMERA_PROFILE_NAME)
    assert sim is not None
    valid_jpeg = jpeg_bytes()

    async def exercise() -> None:
        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            req = await reader.readuntil(b"\r\n\r\n")
            if req.startswith(b"GET /clock "):
                writer.write(_clock_response_bytes(req))
            elif scenario == "redirect":
                writer.write(b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1/other\r\nContent-Length: 0\r\n\r\n")
            elif scenario == "not_found":
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
            elif scenario == "server_error":
                writer.write(b"HTTP/1.1 500 Internal Server Error\r\nContent-Length: 0\r\n\r\n")
            elif scenario == "html":
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 4\r\n\r\n<h1>")
            elif scenario == "corrupt_jpeg":
                payload = b"not-a-jpeg-at-all"
                now_us = int(perf_counter() * 1_000_000)
                writer.write(
                    (
                        f"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nContent-Length: {len(payload)}\r\n"
                        f"X-LAF-Boot-Id: {BOOT_ID_A}\r\nX-LAF-Capture-Seq: 1\r\nX-LAF-Capture-Us: {now_us}\r\n\r\n"
                    ).encode("ascii")
                    + payload
                )
            elif scenario == "truncated_jpeg":
                now_us = int(perf_counter() * 1_000_000)
                writer.write(
                    (
                        f"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nContent-Length: {len(valid_jpeg)}\r\n"
                        f"X-LAF-Boot-Id: {BOOT_ID_A}\r\nX-LAF-Capture-Seq: 1\r\nX-LAF-Capture-Us: {now_us}\r\n\r\n"
                    ).encode("ascii")
                    + valid_jpeg[:100]
                )
            elif scenario == "oversized_jpeg":
                now_us = int(perf_counter() * 1_000_000)
                writer.write(
                    (
                        "HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nContent-Length: 500000\r\n"
                        f"X-LAF-Boot-Id: {BOOT_ID_A}\r\nX-LAF-Capture-Seq: 1\r\nX-LAF-Capture-Us: {now_us}\r\n\r\n"
                    ).encode("ascii")
                )
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            link = Esp32HttpCameraLink(
                sim.profile,
                parse_robot_camera_url(f"http://127.0.0.1:{port}/capture"),
                perf_counter,
                lambda: 1_800_000_000_000,
            )
            try:
                assert await link.synchronize() is False
                with pytest.raises(HttpCameraFault) as exc_info:
                    await link.capture()
                assert exc_info.value.incompatible is expected_incompatible
            finally:
                await link.close()

    asyncio.run(exercise())


def test_http_camera_stall_timeout_and_reconnect_epoch_rotation() -> None:
    sim = load_simulation(BLE_TERMINAL_CAMERA_PROFILE_NAME)
    assert sim is not None
    frame = jpeg_bytes()
    mode = {"behavior": "ok"}
    seq = 0

    async def exercise() -> None:
        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            nonlocal seq
            req = await reader.readuntil(b"\r\n\r\n")
            if req.startswith(b"GET /clock "):
                writer.write(_clock_response_bytes(req))
                await writer.drain()
            elif mode["behavior"] == "stall":
                await asyncio.sleep(1.7)
            else:
                seq += 1
                now_us = int(perf_counter() * 1_000_000)
                writer.write(
                    (
                        f"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame)}\r\n"
                        f"X-LAF-Boot-Id: {BOOT_ID_A}\r\nX-LAF-Capture-Seq: {seq}\r\nX-LAF-Capture-Us: {now_us}\r\n\r\n"
                    ).encode("ascii")
                    + frame
                )
                await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            link = Esp32HttpCameraLink(
                sim.profile,
                parse_robot_camera_url(f"http://127.0.0.1:{port}/capture"),
                perf_counter,
                lambda: 1_800_000_000_000,
            )
            try:
                assert await link.synchronize() is False
                first = await link.capture()
                mode["behavior"] = "stall"
                with pytest.raises(HttpCameraFault):
                    await link.capture()
                mode["behavior"] = "ok"
                assert await link.synchronize() is False
                recovered = await link.capture()
                assert recovered.stream_epoch != first.stream_epoch
                assert recovered.clock_epoch == first.clock_epoch
                assert recovered.sequence > first.sequence
            finally:
                await link.close()

    asyncio.run(exercise())


def test_http_camera_rejects_mdns_resolving_to_non_private_ipv4(monkeypatch: pytest.MonkeyPatch) -> None:
    sim = load_simulation(BLE_TERMINAL_CAMERA_PROFILE_NAME)
    assert sim is not None
    wrote_bytes = False

    class FakeWriter:
        def get_extra_info(self, name: str):
            return ("8.8.8.8", 81) if name == "peername" else None

        def write(self, _data: bytes) -> None:
            nonlocal wrote_bytes
            wrote_bytes = True

        def close(self) -> None:
            pass

        async def wait_closed(self) -> None:
            pass

    async def fake_open_connection(*_args, **_kwargs):
        return asyncio.StreamReader(), FakeWriter()

    monkeypatch.setattr("backend.app.esp32_http_camera.asyncio.open_connection", fake_open_connection)

    async def exercise() -> None:
        link = Esp32HttpCameraLink(
            sim.profile,
            parse_robot_camera_url("http://esp32cam.local:81/stream"),
            perf_counter,
            lambda: 1_800_000_000_000,
        )
        with pytest.raises(HttpCameraFault) as exc_info:
            await link.synchronize()
        assert exc_info.value.incompatible is True
        assert wrote_bytes is False

    asyncio.run(exercise())


def test_http_camera_admits_vga_640x480_without_full_jpeg_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    sim = load_simulation(BLE_TERMINAL_CAMERA_PROFILE_NAME)
    assert sim is not None
    vga_jpeg = jpeg_bytes((640, 480), color="teal")

    def forbid_decode(*_args, **_kwargs):
        raise AssertionError("Full Pillow JPEG decode should not be called during admission")

    monkeypatch.setattr(Image, "open", forbid_decode)
    monkeypatch.setattr(simulation, "read_sample", forbid_decode)

    async def exercise() -> None:
        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            req = await reader.readuntil(b"\r\n\r\n")
            now_us = int(perf_counter() * 1_000_000)
            if req.startswith(b"GET /clock "):
                writer.write(_clock_response_bytes(req, cam_us=now_us))
            elif req.startswith(b"GET /capture "):
                writer.write(
                    (
                        f"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nContent-Length: {len(vga_jpeg)}\r\n"
                        f"X-LAF-Boot-Id: {BOOT_ID_A}\r\nX-LAF-Capture-Seq: 1\r\nX-LAF-Capture-Us: {now_us}\r\n\r\n"
                    ).encode("ascii")
                    + vga_jpeg
                )
            else:
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary=frame\r\n\r\n"
                    b"--frame\r\nContent-Type: image/jpeg\r\n"
                    + (
                        f"Content-Length: {len(vga_jpeg)}\r\n"
                        f"X-LAF-Boot-Id: {BOOT_ID_A}\r\nX-LAF-Capture-Seq: 1\r\nX-LAF-Capture-Us: {now_us}\r\n\r\n"
                    ).encode("ascii")
                    + vga_jpeg
                    + b"\r\n--frame--\r\n"
                )
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            capture_link = Esp32HttpCameraLink(
                sim.profile,
                parse_robot_camera_url(f"http://127.0.0.1:{port}/capture"),
                perf_counter,
                lambda: 1_800_000_000_000,
            )
            stream_link = Esp32HttpCameraLink(
                sim.profile,
                parse_robot_camera_url(f"http://127.0.0.1:{port}/stream"),
                perf_counter,
                lambda: 1_800_000_000_000,
            )
            try:
                assert await capture_link.synchronize() is False
                cap = await capture_link.capture()
                assert await stream_link.synchronize() is False
                streamed = await stream_link.capture()
                assert (cap.width, cap.height) == (640, 480)
                assert cap.jpeg == vga_jpeg
                assert (streamed.width, streamed.height) == (640, 480)
                assert streamed.jpeg == vga_jpeg
            finally:
                await capture_link.close()
                await stream_link.close()

    asyncio.run(exercise())


def test_http_camera_rejects_oversized_and_out_of_bounds_vga_frames() -> None:
    sim = load_simulation(BLE_TERMINAL_CAMERA_PROFILE_NAME)
    assert sim is not None
    # Exceeds profile max_frame_bytes - max_header_bytes - 4
    oversized_payload = jpeg_bytes((640, 480), color="white") + (b"\x00" * sim.profile.bound("max_frame_bytes"))
    # Exceeds profile max_frame_width (640) / max_frame_height (480)
    oversized_dims = jpeg_bytes((800, 600), color="purple")
    # Malformed SOF missing before SOS
    malformed_no_sof = b"\xff\xd8\xff\xda\x00\x04\x01\x00\xaa\xff\xd9"

    for payload in (oversized_payload, oversized_dims, malformed_no_sof):
        async def exercise(frame_bytes: bytes = payload) -> None:
            async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
                req = await reader.readuntil(b"\r\n\r\n")
                now_us = int(perf_counter() * 1_000_000)
                if req.startswith(b"GET /clock "):
                    writer.write(_clock_response_bytes(req, cam_us=now_us))
                else:
                    writer.write(
                        (
                            f"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame_bytes)}\r\n"
                            f"X-LAF-Boot-Id: {BOOT_ID_A}\r\nX-LAF-Capture-Seq: 1\r\nX-LAF-Capture-Us: {now_us}\r\n\r\n"
                        ).encode("ascii")
                        + frame_bytes
                    )
                await writer.drain()
                writer.close()
                await writer.wait_closed()

            server = await asyncio.start_server(handle, "127.0.0.1", 0)
            async with server:
                port = server.sockets[0].getsockname()[1]
                link = Esp32HttpCameraLink(
                    sim.profile,
                    parse_robot_camera_url(f"http://127.0.0.1:{port}/capture"),
                    perf_counter,
                    lambda: 1_800_000_000_000,
                )
                try:
                    assert await link.synchronize() is False
                    with pytest.raises(HttpCameraFault):
                        await link.capture()
                finally:
                    await link.close()

        asyncio.run(exercise())


def test_validate_jpeg_header_checks_bounds_markers_sof_and_expected() -> None:
    sim = load_simulation(BLE_TERMINAL_CAMERA_PROFILE_NAME)
    assert sim is not None
    profile = sim.profile
    vga = jpeg_bytes((640, 480), color="orange")

    sample = validate_jpeg_header(vga, profile, expected=(640, 480))
    assert (sample.width, sample.height) == (640, 480)
    assert sample.jpeg == vga

    # Progressive SOF2 (0xC2) JPEG is also accepted
    with Image.new("RGB", (640, 480), "blue") as img, BytesIO() as out:
        img.save(out, format="JPEG", progressive=True)
        progressive_vga = out.getvalue()
    assert (validate_jpeg_header(progressive_vga, profile, expected=(640, 480)).width) == 640

    # Dimension mismatch against expected
    with pytest.raises(ValueError):
        validate_jpeg_header(vga, profile, expected=(320, 240))

    # Too short, bad SOI/EOI, missing SOF, duplicate SOF, truncated SOF, missing SOS, oversized
    sof0_640x480 = b"\xff\xc0\x00\x0b\x08\x01\xe0\x02\x80\x01\x01\x11\x00"
    sos = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00"
    invalid_cases = [
        b"\xff\xd8\xff\xd9",  # len < 10
        b"\x00\xd8" + sof0_640x480 + sos + b"\xaa\xff\xd9",  # bad SOI
        b"\xff\xd8" + sof0_640x480 + sos + b"\xaa\xff\x00",  # bad EOI
        b"\xff\xd8" + sos + b"\xaa\xff\xd9",  # missing SOF
        b"\xff\xd8" + sof0_640x480 + sof0_640x480 + sos + b"\xaa\xff\xd9",  # duplicate SOF
        b"\xff\xd8\xff\xc0\x00\x06\x08\x01\xe0\x02" + sos + b"\xaa\xff\xd9",  # truncated SOF (<8)
        b"\xff\xd8" + sof0_640x480 + b"\xff\xd9",  # missing SOS
        b"\xff\xd8" + sof0_640x480 + sos + b"\xff\xd9",  # empty scan after SOS
        b"\xff\xd8" + b"\xff\xfe\x00" + bytes([255]) + b"\xff\xd9",  # segment exceeds frame
        b"\xff\xd8" + sof0_640x480 + sos + (b"\x00" * profile.bound("max_frame_bytes")) + b"\xff\xd9",  # too large
    ]
    for bad in invalid_cases:
        with pytest.raises(ValueError):
            validate_jpeg_header(bad, profile)


def test_http_camera_clock_port_and_synchronize_lifecycle() -> None:
    import json
    import math

    sim = load_simulation(BLE_TERMINAL_CAMERA_PROFILE_NAME)
    assert sim is not None

    stream_81 = Esp32HttpCameraLink(
        sim.profile,
        parse_robot_camera_url("http://192.168.1.50:81/stream"),
        perf_counter,
        lambda: 1_800_000_000_000,
    )
    assert stream_81.clock_port == 80
    assert stream_81.clock_epoch is None
    assert stream_81.clock_deadline == -math.inf
    assert stream_81.sync_due() is True

    custom_port = Esp32HttpCameraLink(
        sim.profile,
        parse_robot_camera_url("http://192.168.1.50:8080/stream"),
        perf_counter,
        lambda: 1_800_000_000_000,
    )
    assert custom_port.clock_port == 8080

    override_port = Esp32HttpCameraLink(
        sim.profile,
        parse_robot_camera_url("http://127.0.0.1:50081/stream"),
        perf_counter,
        lambda: 1_800_000_000_000,
        clock_port=50080,
    )
    assert override_port.clock_port == 50080

    now = 10.0
    boot_id = {"value": BOOT_ID_A}

    async def exercise() -> None:
        nonlocal now

        async def handle_clock(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            nonlocal now
            raw = await reader.readuntil(b"\r\n\r\n")
            headers: dict[str, str] = {}
            for line in raw.split(b"\r\n")[1:-2]:
                k, _, v = line.partition(b":")
                headers[k.decode("ascii").lower()] = v.decode("ascii").strip()
            now += 0.001
            rx_us = 1_000_100
            tx_us = 1_000_200
            body = json.dumps({
                "boot_id": boot_id["value"],
                "camera_rx_us": rx_us,
                "camera_tx_us": tx_us,
            }).encode("utf-8")
            resp = (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: application/json\r\n"
                "Cache-Control: no-store\r\n"
                f"X-LAF-Boot-Id: {boot_id['value']}\r\n"
                f"X-LAF-Clock-Rx-Us: {rx_us}\r\n"
                f"X-LAF-Clock-Tx-Us: {tx_us}\r\n"
                f"X-LAF-Request: {headers['x-laf-request']}\r\n"
                f"Content-Length: {len(body)}\r\n\r\n"
            ).encode("ascii") + body
            writer.write(resp)
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(handle_clock, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            link = Esp32HttpCameraLink(
                sim.profile,
                parse_robot_camera_url(f"http://127.0.0.1:{port}/stream"),
                lambda: now,
                lambda: 1_800_000_000_000,
            )
            with pytest.raises(HttpCameraFault, match="not synchronized"):
                await link.capture()
            assert await link.synchronize() is False
            assert link.clock_epoch == BOOT_ID_A
            assert link.sync_due() is False
            interval_s = sim.profile.bound("camera_sync_interval_ms") / 1000
            assert link.clock_deadline == pytest.approx(10.001 + interval_s)
            now += interval_s / 2
            assert link.sync_due() is True
            assert await link.synchronize() is False
            boot_id["value"] = BOOT_ID_B
            assert await link.synchronize() is True
            assert link.clock_epoch == BOOT_ID_B

    asyncio.run(exercise())


@pytest.mark.parametrize("fault, expected_incompatible", [
    ("request_mismatch", False),
    ("missing_request_echo", False),
    ("bad_boot_id", True),
    ("header_body_mismatch", True),
    ("reverse_clock", False),
    ("impossible_processing", False),
    ("rtt_zero", False),
    ("rtt_exceeded", False),
    ("uncertainty_exceeded", False),
    ("redirect", True),
    ("not_found", True),
    ("server_error", False),
    ("bad_content_type", True),
    ("malformed_json", True),
    ("duplicate_json_key", True),
    ("nonfinite_json", True),
    ("extra_json_field", True),
])
def test_http_camera_clock_exchange_rejects_invalid_and_clears_estimate(
    fault: str, expected_incompatible: bool,
) -> None:
    import json
    import math

    sim = load_simulation(BLE_TERMINAL_CAMERA_PROFILE_NAME)
    assert sim is not None
    now = 20.0
    mode = {"fault": "ok"}

    async def exercise() -> None:
        nonlocal now

        async def handle_clock(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            nonlocal now
            raw = await reader.readuntil(b"\r\n\r\n")
            headers: dict[str, str] = {}
            for line in raw.split(b"\r\n")[1:-2]:
                k, _, v = line.partition(b":")
                headers[k.decode("ascii").lower()] = v.decode("ascii").strip()

            cur = mode["fault"]
            if cur == "redirect":
                writer.write(b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1/\r\nContent-Length: 0\r\n\r\n")
            elif cur == "not_found":
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
            elif cur == "server_error":
                writer.write(b"HTTP/1.1 500 Internal Server Error\r\nContent-Length: 0\r\n\r\n")
            else:
                delay_s = {
                    "rtt_zero": 0.0,
                    "rtt_exceeded": (sim.profile.bound("camera_sync_max_rtt_us") + 5_000) / 1_000_000,
                    "uncertainty_exceeded": (sim.profile.bound("clock_uncertainty_limit_us") + 5_000) / 1_000_000,
                }.get(cur, 0.001)
                now += delay_s
                rx_us = 2_000_000
                tx_us = 2_000_100
                if cur == "reverse_clock":
                    tx_us = 1_999_999
                elif cur == "impossible_processing":
                    tx_us = 2_005_000
                elif cur == "uncertainty_exceeded":
                    tx_us = 2_000_000
                boot = BOOT_ID_A.upper() if cur == "bad_boot_id" else BOOT_ID_A
                req_echo = "wrong-nonce" if cur == "request_mismatch" else headers["x-laf-request"]
                ctype = "text/plain" if cur == "bad_content_type" else "application/json"
                if cur == "malformed_json":
                    body = b"{not json"
                elif cur == "duplicate_json_key":
                    body = (
                        f'{{"boot_id":"{boot}","boot_id":"{boot}",'
                        f'"camera_rx_us":{rx_us},"camera_tx_us":{tx_us}}}'
                    ).encode("utf-8")
                elif cur == "nonfinite_json":
                    body = (
                        f'{{"boot_id":"{boot}","camera_rx_us":NaN,"camera_tx_us":{tx_us}}}'
                    ).encode("utf-8")
                else:
                    payload: dict[str, object] = {
                        "boot_id": boot,
                        "camera_rx_us": rx_us,
                        "camera_tx_us": tx_us,
                    }
                    if cur == "extra_json_field":
                        payload["extra"] = 1
                    body = json.dumps(payload).encode("utf-8")
                hdr_rx = rx_us + 1 if cur == "header_body_mismatch" else rx_us
                extra_hdr = "" if cur == "missing_request_echo" else f"X-LAF-Request: {req_echo}\r\n"
                writer.write((
                    "HTTP/1.1 200 OK\r\n"
                    f"Content-Type: {ctype}\r\n"
                    f"X-LAF-Boot-Id: {boot}\r\n"
                    f"X-LAF-Clock-Rx-Us: {hdr_rx}\r\n"
                    f"X-LAF-Clock-Tx-Us: {tx_us}\r\n"
                    f"{extra_hdr}"
                    f"Content-Length: {len(body)}\r\n\r\n"
                ).encode("ascii") + body)
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(handle_clock, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            link = Esp32HttpCameraLink(
                sim.profile,
                parse_robot_camera_url(f"http://127.0.0.1:{port}/stream"),
                lambda: now,
                lambda: 1_800_000_000_000,
            )
            assert await link.synchronize() is False
            assert link.clock_deadline > now
            mode["fault"] = fault
            with pytest.raises(HttpCameraFault) as exc_info:
                await link.synchronize()
            assert exc_info.value.incompatible is expected_incompatible
            assert link.clock_deadline == -math.inf
            assert link.sync_due() is True
            with pytest.raises(HttpCameraFault, match="not synchronized"):
                await link.capture()

    asyncio.run(exercise())


def test_http_camera_frame_metadata_age_bound_and_sequence_validation() -> None:
    import json
    import math

    sim = load_simulation(BLE_TERMINAL_CAMERA_PROFILE_NAME)
    assert sim is not None
    frame1 = jpeg_bytes(color="teal")
    frame2 = jpeg_bytes(color="coral")
    now = 10.0

    async def exercise() -> None:
        nonlocal now
        stream_batches: list[list[tuple[str, str, str, bytes]]] = [
            [(BOOT_ID_A, "1", "510000", frame1), (BOOT_ID_A, "1", "510000", frame2)],  # valid, then duplicate
            [(BOOT_ID_A, "2", "509000", frame2)],  # regressing us
            [(BOOT_ID_A, "1", "520000", frame2)],  # regressing seq
            [(BOOT_ID_A, "2", "525000", frame2), (BOOT_ID_B, "1", "1000", frame1)],    # valid advance, then mid-stream boot_id change
        ]
        batch_idx = 0

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            nonlocal now, batch_idx
            raw = await reader.readuntil(b"\r\n\r\n")
            first_line = raw.split(b"\r\n", 1)[0]
            headers: dict[str, str] = {}
            for line in raw.split(b"\r\n")[1:-2]:
                k, _, v = line.partition(b":")
                headers[k.decode("ascii").lower()] = v.decode("ascii").strip()

            if first_line.startswith(b"GET /clock "):
                now += 0.001
                body = json.dumps({
                    "boot_id": BOOT_ID_A,
                    "camera_rx_us": 500_000,
                    "camera_tx_us": 500_000,
                }).encode("utf-8")
                writer.write((
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: application/json\r\n"
                    f"X-LAF-Boot-Id: {BOOT_ID_A}\r\n"
                    "X-LAF-Clock-Rx-Us: 500000\r\n"
                    "X-LAF-Clock-Tx-Us: 500000\r\n"
                    f"X-LAF-Request: {headers['x-laf-request']}\r\n"
                    f"Content-Length: {len(body)}\r\n\r\n"
                ).encode("ascii") + body)
                await writer.drain()
            else:
                batch = stream_batches[batch_idx]
                batch_idx += 1
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary=frame\r\n\r\n")
                await writer.drain()
                for boot, seq, ts, payload in batch:
                    writer.write((
                        "--frame\r\n"
                        "Content-Type: image/jpeg\r\n"
                        f"Content-Length: {len(payload)}\r\n"
                        f"X-LAF-Boot-Id: {boot}\r\n"
                        f"X-LAF-Capture-Seq: {seq}\r\n"
                        f"X-LAF-Capture-Us: {ts}\r\n\r\n"
                    ).encode("ascii") + payload + b"\r\n")
                    await writer.drain()
                    await asyncio.sleep(0.01)
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            link = Esp32HttpCameraLink(
                sim.profile,
                parse_robot_camera_url(f"http://127.0.0.1:{port}/stream"),
                lambda: now,
                lambda: 1_800_000_000_000,
            )
            try:
                assert await link.synchronize() is False
                now = 10.020
                first = await link.capture()
                # Worked example: sent=10_000_000, rx=tx=500_000, rtt=1000, guard=3,
                # drift(10_000)=12, low=9_499_985, observed=10_020_000, source=510_000 -> age_us=10_015 -> 11 ms.
                assert first.age_ms == 11
                assert first.clock_epoch == BOOT_ID_A
                assert first.sequence == 1
                assert first.source_us == 510_000

                # Duplicate, regressing ts, regressing seq each fail without epoch_changed.
                for _ in range(3):
                    with pytest.raises(HttpCameraFault) as exc_info:
                        await link.capture()
                    assert exc_info.value.epoch_changed is False

                now = 10.035
                second = await link.capture()
                assert second.sequence == 2
                assert second.source_us == 525_000
                assert second.stream_epoch != first.stream_epoch

                with pytest.raises(HttpCameraFault) as epoch_exc:
                    await link.capture()
                assert epoch_exc.value.epoch_changed is True
                assert link.clock_deadline == -math.inf
                assert link.sync_due() is True
            finally:
                await link.close()

    asyncio.run(exercise())


@pytest.mark.parametrize("bad_field", ["missing_boot", "bad_boot", "missing_seq", "zero_seq", "bad_us"])
def test_http_camera_rejects_missing_or_malformed_frame_metadata(bad_field: str) -> None:
    import json

    sim = load_simulation(BLE_TERMINAL_CAMERA_PROFILE_NAME)
    assert sim is not None
    jpeg = jpeg_bytes()
    now = 5.0

    async def exercise() -> None:
        nonlocal now

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            nonlocal now
            raw = await reader.readuntil(b"\r\n\r\n")
            first_line = raw.split(b"\r\n", 1)[0]
            headers: dict[str, str] = {}
            for line in raw.split(b"\r\n")[1:-2]:
                k, _, v = line.partition(b":")
                headers[k.decode("ascii").lower()] = v.decode("ascii").strip()

            if first_line.startswith(b"GET /clock "):
                now += 0.001
                body = json.dumps({
                    "boot_id": BOOT_ID_A,
                    "camera_rx_us": 100_000,
                    "camera_tx_us": 100_000,
                }).encode("utf-8")
                writer.write((
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: application/json\r\n"
                    f"X-LAF-Boot-Id: {BOOT_ID_A}\r\n"
                    "X-LAF-Clock-Rx-Us: 100000\r\n"
                    "X-LAF-Clock-Tx-Us: 100000\r\n"
                    f"X-LAF-Request: {headers['x-laf-request']}\r\n"
                    f"Content-Length: {len(body)}\r\n\r\n"
                ).encode("ascii") + body)
            else:
                extra = []
                if bad_field == "missing_boot":
                    extra.extend(["X-LAF-Capture-Seq: 1", "X-LAF-Capture-Us: 105000"])
                elif bad_field == "bad_boot":
                    extra.extend(["X-LAF-Boot-Id: not-hex", "X-LAF-Capture-Seq: 1", "X-LAF-Capture-Us: 105000"])
                elif bad_field == "missing_seq":
                    extra.extend([f"X-LAF-Boot-Id: {BOOT_ID_A}", "X-LAF-Capture-Us: 105000"])
                elif bad_field == "zero_seq":
                    extra.extend([f"X-LAF-Boot-Id: {BOOT_ID_A}", "X-LAF-Capture-Seq: 0", "X-LAF-Capture-Us: 105000"])
                elif bad_field == "bad_us":
                    extra.extend([f"X-LAF-Boot-Id: {BOOT_ID_A}", "X-LAF-Capture-Seq: 1", "X-LAF-Capture-Us: 01"])
                hdr_block = "\r\n".join(extra) + ("\r\n" if extra else "")
                writer.write((
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: image/jpeg\r\n"
                    f"Content-Length: {len(jpeg)}\r\n"
                    f"{hdr_block}\r\n"
                ).encode("ascii") + jpeg)
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            link = Esp32HttpCameraLink(
                sim.profile,
                parse_robot_camera_url(f"http://127.0.0.1:{port}/capture"),
                lambda: now,
                lambda: 1_800_000_000_000,
            )
            try:
                assert await link.synchronize() is False
                now += 0.005
                with pytest.raises(HttpCameraFault) as exc_info:
                    await link.capture()
                assert exc_info.value.incompatible is True
            finally:
                await link.close()

    asyncio.run(exercise())


@pytest.mark.parametrize("case", ["expired_sync", "too_old", "future_source_us"])
def test_http_camera_rejects_expired_sync_and_unbounded_or_old_age(case: str) -> None:
    sim = load_simulation(BLE_TERMINAL_CAMERA_PROFILE_NAME)
    assert sim is not None
    jpeg = jpeg_bytes()
    now = 30.0

    async def exercise() -> None:
        nonlocal now

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            nonlocal now
            req = await reader.readuntil(b"\r\n\r\n")
            if req.startswith(b"GET /clock "):
                now += 0.0005
                writer.write(_clock_response_bytes(req, cam_us=1_500_000))
            else:
                if case == "future_source_us":
                    source_us = 1_900_000  # way ahead of rx/tx=1_500_000 at now=30.005
                elif case == "too_old":
                    source_us = 900_000  # 600 ms before rx/tx=1_500_000, + 950 ms host elapsed -> 1550 ms >= 1500 ms
                else:
                    source_us = 2_500_000
                writer.write((
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: image/jpeg\r\n"
                    f"Content-Length: {len(jpeg)}\r\n"
                    f"X-LAF-Boot-Id: {BOOT_ID_A}\r\n"
                    "X-LAF-Capture-Seq: 1\r\n"
                    f"X-LAF-Capture-Us: {source_us}\r\n\r\n"
                ).encode("ascii") + jpeg)
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            link = Esp32HttpCameraLink(
                sim.profile,
                parse_robot_camera_url(f"http://127.0.0.1:{port}/capture"),
                lambda: now,
                lambda: 1_800_000_000_000,
            )
            try:
                assert await link.synchronize() is False
                if case == "expired_sync":
                    now = 30.0 + sim.profile.bound("camera_sync_interval_ms") / 1000 + 0.050
                    expected = "expired"
                elif case == "too_old":
                    now = 30.950  # sync still fresh (< 1000 ms), frame age >= 1500 ms
                    expected = "too old"
                else:
                    now = 30.005
                    expected = "bounded"
                with pytest.raises(HttpCameraFault, match=expected):
                    await link.capture()
                assert link.clock_deadline == -math.inf
            finally:
                await link.close()

    asyncio.run(exercise())
