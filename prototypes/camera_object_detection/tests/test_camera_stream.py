import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from camera_stream import CameraStream, MjpegParser, parse_boundary


def jpeg(payload: bytes) -> bytes:
    return b"\xff\xd8" + payload + b"\xff\xd9"


def part(body: bytes, *, length: bool = True, boundary: bytes = b"frame") -> bytes:
    head = b"\r\n--" + boundary + b"\r\nContent-Type: image/jpeg\r\n"
    if length:
        head += b"Content-Length: " + str(len(body)).encode() + b"\r\n"
    head += b"X-Timestamp: 7.1\r\n\r\n"
    return head + body


def test_parse_boundary():
    assert parse_boundary("multipart/x-mixed-replace; boundary=frame") == b"frame"
    assert parse_boundary('multipart/x-mixed-replace; boundary="--frame"') == b"frame"
    assert parse_boundary("multipart/x-mixed-replace;boundary=123456789000000000000987654321") == \
        b"123456789000000000000987654321"
    with pytest.raises(ValueError):
        parse_boundary("image/jpeg")


def test_yields_each_complete_frame_with_content_length():
    a, b = jpeg(b"aaaa"), jpeg(b"bbbbbb")
    assert MjpegParser(b"frame").feed(part(a) + part(b)) == [a, b]


def test_frame_split_across_arbitrary_chunks():
    frames = [jpeg(b"x" * 300), jpeg(b"y" * 50)]
    stream = b"".join(part(f) for f in frames)
    parser = MjpegParser(b"frame")
    out: list[bytes] = []
    for i in range(0, len(stream), 7):
        out += parser.feed(stream[i:i + 7])
    assert out == frames


def test_without_content_length_scans_for_the_next_boundary():
    a, b = jpeg(b"aaa"), jpeg(b"bbb")
    parser = MjpegParser(b"frame")
    assert parser.feed(part(a, length=False)) == []
    assert parser.feed(part(b, length=False)) == [a]


def test_camera_web_server_boundary_format():
    boundary = b"123456789000000000000987654321"
    f = jpeg(b"cws")
    assert MjpegParser(boundary).feed(part(f, boundary=boundary) + part(f, boundary=boundary)) == [f, f]


def test_corrupt_or_oversized_parts_are_dropped():
    parser = MjpegParser(b"frame", max_jpeg_bytes=64)
    good = jpeg(b"ok")
    assert parser.feed(part(b"not a jpeg") + part(jpeg(b"q" * 200)) + part(good)) == [good]
    assert parser.dropped >= 2


def test_is_fresh_tracks_frame_age():
    t = [100.0]
    stream = CameraStream(None, clock=lambda: t[0])
    assert not stream.is_fresh()
    stream._publish(jpeg(b"a"))
    assert stream.is_fresh()
    t[0] = 102.1
    assert not stream.is_fresh()
    assert not stream.status()["connected"]


# --- a real loopback MJPEG server (stands in for the ESP32-CAM's HTTP endpoint in tests only) ---

class _Mjpeg(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    chunked = False
    open_streams = 0
    lock = threading.Lock()

    def log_message(self, *args):
        return

    def do_GET(self):
        cls = type(self)
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace;boundary=frame")
        if cls.chunked:
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        with cls.lock:
            cls.open_streams += 1
        try:
            n = 0
            while n < 2000:
                n += 1
                data = part(jpeg(b"%d" % n), length=n % 2 == 0)
                if cls.chunked:
                    data = b"%x\r\n" % len(data) + data + b"\r\n"
                self.wfile.write(data)
                self.wfile.flush()
                time.sleep(0.01)
        except OSError:
            pass
        finally:
            with cls.lock:
                cls.open_streams -= 1


@pytest.fixture(params=[False, True], ids=["plain", "chunked"])
def mjpeg_server(request):
    handler = type("H", (_Mjpeg,), {"chunked": request.param, "open_streams": 0, "lock": threading.Lock()})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1], handler
    finally:
        httpd.shutdown()
        httpd.server_close()


def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_stream_keeps_newest_frame_and_stop_closes_the_connection(mjpeg_server):
    port, handler = mjpeg_server
    stream = CameraStream(f"http://127.0.0.1:{port}/stream")
    stream.start()
    try:
        assert wait_for(lambda: stream.status()["frames"] >= 5)
        assert stream.status()["connected"]
        first = stream.latest()
        assert wait_for(lambda: stream.latest().seq > first.seq)
    finally:
        stream.stop()
    assert not stream.running
    assert stream.latest() is None
    assert wait_for(lambda: handler.open_streams == 0), "the ESP32-CAM stream slot must be released"

    stream.start()  # Tab 1 re-activated: reconnects
    try:
        assert wait_for(lambda: stream.status()["connected"])
        assert stream.connections == 2
    finally:
        stream.stop()
    assert wait_for(lambda: handler.open_streams == 0)


def test_unreachable_camera_reports_an_error_and_stops_cleanly():
    import socket

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()  # nothing listens here now
    stream = CameraStream(f"http://127.0.0.1:{port}/stream")
    stream.start()
    try:
        assert wait_for(lambda: stream.status()["error"] is not None)
        assert not stream.status()["connected"]
    finally:
        t0 = time.monotonic()
        stream.stop()
        assert time.monotonic() - t0 < 3.5
