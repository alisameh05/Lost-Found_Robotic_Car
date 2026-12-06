import pytest
from camera_stream import MjpegParser, parse_boundary
from lan import stream_url_for


def jpeg(payload: bytes) -> bytes:
    return b"\xff\xd8" + payload + b"\xff\xd9"


def part(body: bytes, *, length: bool = True) -> bytes:
    head = b"\r\n--frame\r\nContent-Type: image/jpeg\r\n"
    if length:
        head += b"Content-Length: " + str(len(body)).encode() + b"\r\n"
    head += b"X-LAF-Capture-Seq: 7\r\n\r\n"
    return head + body


def test_parse_boundary():
    assert parse_boundary("multipart/x-mixed-replace; boundary=frame") == b"frame"
    assert parse_boundary('multipart/x-mixed-replace; boundary="--frame"') == b"frame"
    with pytest.raises(ValueError):
        parse_boundary("image/jpeg")


def test_yields_each_complete_frame_with_content_length():
    a, b = jpeg(b"aaaa"), jpeg(b"bbbbbb")
    parser = MjpegParser(b"frame")
    assert parser.feed(part(a) + part(b)) == [a, b]


def test_frame_split_across_arbitrary_chunks():
    frames = [jpeg(b"x" * 300), jpeg(b"y" * 50)]
    stream = b"".join(part(f) for f in frames)
    parser = MjpegParser(b"frame")
    out: list[bytes] = []
    for i in range(0, len(stream), 7):
        out += parser.feed(stream[i:i + 7])
    assert out == frames


def test_incomplete_frame_is_not_emitted_until_complete():
    f = jpeg(b"z" * 100)
    data = part(f)
    parser = MjpegParser(b"frame")
    assert parser.feed(data[:-10]) == []
    assert parser.feed(data[-10:]) == [f]


def test_without_content_length_uses_next_boundary():
    a, b = jpeg(b"aaa"), jpeg(b"bbb")
    parser = MjpegParser(b"frame")
    assert parser.feed(part(a, length=False)) == []  # needs the next boundary to end the part
    assert parser.feed(part(b, length=False)) == [a]


def test_corrupt_or_oversized_parts_are_dropped():
    parser = MjpegParser(b"frame", max_jpeg_bytes=64)
    good = jpeg(b"ok")
    out = parser.feed(part(b"not a jpeg") + part(jpeg(b"q" * 200)) + part(good))
    assert out == [good]
    assert parser.dropped >= 2


def test_garbage_before_first_boundary_is_ignored():
    f = jpeg(b"hello")
    assert MjpegParser(b"frame").feed(b"junk" * 10 + part(f)) == [f]


def test_stream_url_defaults(monkeypatch):
    monkeypatch.setattr("lan.socket.getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("192.168.1.152", 80))])
    assert stream_url_for("http://192.168.1.152") == "http://192.168.1.152:81/stream"
    assert stream_url_for("http://192.168.1.152:81/stream") == "http://192.168.1.152:81/stream"
    assert stream_url_for("http://192.168.1.152:8080") == "http://192.168.1.152:8080/stream"


def test_stream_url_refuses_public_hosts(monkeypatch):
    monkeypatch.setattr("lan.socket.getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("8.8.8.8", 80))])
    with pytest.raises(ValueError):
        stream_url_for("http://example.com")
    with pytest.raises(ValueError):
        stream_url_for("https://192.168.1.5")


def test_is_fresh_tracks_frame_age():
    from camera_stream import CameraStream

    t = [100.0]
    stream = CameraStream(None, clock=lambda: t[0])
    assert not stream.is_fresh()
    stream._publish(jpeg(b"a"))
    assert stream.is_fresh()
    t[0] = 101.9
    assert stream.is_fresh()
    t[0] = 102.1
    assert not stream.is_fresh()
    assert not stream.status()["connected"]
