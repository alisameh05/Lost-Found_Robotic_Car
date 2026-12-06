import asyncio
from io import BytesIO
from time import monotonic

import pytest
from PIL import Image

from backend.app import simulation
from backend.app.esp32_http_camera import (
    Esp32HttpCameraLink,
    HttpCameraFault,
    parse_robot_camera_url,
)
from backend.app.simulation import BLE_TERMINAL_CAMERA_PROFILE_NAME, load_simulation, validate_jpeg_header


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

    async def exercise() -> None:
        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            header = (
                f"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\n"
                f"Content-Length: {len(sample_jpeg)}\r\nCache-Control: no-store\r\n\r\n"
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
                monotonic,
                lambda: 1_800_000_000_000,
            )
            try:
                first = await link.capture()
                started_second = monotonic()
                second = await link.capture()
                elapsed = monotonic() - started_second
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
            assert second.clock_epoch == first.clock_epoch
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
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary="--frame"\r\n\r\n')
            for frame in (frame1, frame2):
                part_header = b"Content-Type: image/jpeg\r\n"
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
                monotonic,
                lambda: 1_800_000_000_000,
            )
            try:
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
            await reader.readuntil(b"\r\n\r\n")
            writer.write(
                f"HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace;boundary={boundary}\r\n"
                "Transfer-Encoding: chunked\r\nCache-Control: no-store\r\n\r\n".encode("ascii")
            )
            for idx, frame in enumerate((frame1, frame2), start=1):
                send_chunk(writer, f"\r\n--{boundary}\r\n".encode("ascii"))
                send_chunk(
                    writer,
                    f"Content-Type: image/jpeg\r\nContent-Length: {len(frame)}\r\nX-Timestamp: 10.{idx:06d}\r\n\r\n".encode("ascii"),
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
                monotonic,
                lambda: 1_800_000_000_000,
            )
            try:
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
            await reader.readuntil(b"\r\n\r\n")
            if scenario == "redirect":
                writer.write(b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1/other\r\nContent-Length: 0\r\n\r\n")
            elif scenario == "not_found":
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
            elif scenario == "server_error":
                writer.write(b"HTTP/1.1 500 Internal Server Error\r\nContent-Length: 0\r\n\r\n")
            elif scenario == "html":
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 4\r\n\r\n<h1>")
            elif scenario == "corrupt_jpeg":
                payload = b"not-a-jpeg-at-all"
                writer.write(
                    f"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nContent-Length: {len(payload)}\r\n\r\n".encode("ascii")
                    + payload
                )
            elif scenario == "truncated_jpeg":
                writer.write(
                    f"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nContent-Length: {len(valid_jpeg)}\r\n\r\n".encode("ascii")
                    + valid_jpeg[:100]
                )
            elif scenario == "oversized_jpeg":
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nContent-Length: 500000\r\n\r\n")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            link = Esp32HttpCameraLink(
                sim.profile,
                parse_robot_camera_url(f"http://127.0.0.1:{port}/capture"),
                monotonic,
                lambda: 1_800_000_000_000,
            )
            try:
                with pytest.raises(HttpCameraFault) as exc_info:
                    await link.capture()
                assert exc_info.value.incompatible is expected_incompatible
            finally:
                await link.close()

    asyncio.run(exercise())


def test_http_camera_stall_timeout_and_reconnect_epoch_rotation() -> None:
    sim = load_simulation(BLE_TERMINAL_CAMERA_PROFILE_NAME)
    assert sim is not None
    # Use a tighter capture_age_limit_ms profile copy via a custom profile or real stall > 1.5s?
    # Let's test real stall against a small custom profile or test 1.6s stall with the real profile.
    frame = jpeg_bytes()
    mode = {"behavior": "ok"}

    async def exercise() -> None:
        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await reader.readuntil(b"\r\n\r\n")
            if mode["behavior"] == "stall":
                await asyncio.sleep(1.7)
            else:
                writer.write(
                    f"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame)}\r\n\r\n".encode("ascii")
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
                monotonic,
                lambda: 1_800_000_000_000,
            )
            try:
                first = await link.capture()
                mode["behavior"] = "stall"
                with pytest.raises(HttpCameraFault):
                    await link.capture()
                mode["behavior"] = "ok"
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
            monotonic,
            lambda: 1_800_000_000_000,
        )
        with pytest.raises(HttpCameraFault) as exc_info:
            await link.capture()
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
            if req.startswith(b"GET /capture "):
                writer.write(
                    f"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nContent-Length: {len(vga_jpeg)}\r\n\r\n".encode("ascii")
                    + vga_jpeg
                )
            else:
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary=frame\r\n\r\n"
                    b"--frame\r\nContent-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(vga_jpeg)}\r\n\r\n".encode("ascii")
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
                monotonic,
                lambda: 1_800_000_000_000,
            )
            stream_link = Esp32HttpCameraLink(
                sim.profile,
                parse_robot_camera_url(f"http://127.0.0.1:{port}/stream"),
                monotonic,
                lambda: 1_800_000_000_000,
            )
            try:
                cap = await capture_link.capture()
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
                await reader.readuntil(b"\r\n\r\n")
                writer.write(
                    f"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame_bytes)}\r\n\r\n".encode("ascii")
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
                    monotonic,
                    lambda: 1_800_000_000_000,
                )
                try:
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
