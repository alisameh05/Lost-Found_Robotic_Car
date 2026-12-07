import pytest
from lan import capture_url_for, stream_url_for, validate_lan_http_url


def resolve_to(monkeypatch, addr):
    monkeypatch.setattr("lan.socket.getaddrinfo", lambda *a, **k: [(2, 1, 6, "", (addr, 80))])


def test_base_url_maps_to_the_esp32_stream_and_capture_ports(monkeypatch):
    resolve_to(monkeypatch, "192.168.1.152")
    assert stream_url_for("http://192.168.1.152") == "http://192.168.1.152:81/stream"
    assert capture_url_for("http://192.168.1.152") == "http://192.168.1.152/capture"


def test_explicit_stream_url_is_kept_and_capture_goes_back_to_port_80(monkeypatch):
    resolve_to(monkeypatch, "192.168.1.152")
    assert stream_url_for("http://192.168.1.152:81/stream") == "http://192.168.1.152:81/stream"
    assert capture_url_for("http://192.168.1.152:81/stream") == "http://192.168.1.152/capture"


def test_custom_port_is_kept_for_both(monkeypatch):
    resolve_to(monkeypatch, "10.0.0.7")
    assert stream_url_for("http://10.0.0.7:8080") == "http://10.0.0.7:8080/stream"
    assert capture_url_for("http://10.0.0.7:8080") == "http://10.0.0.7:8080/capture"


def test_hostname_is_pinned_to_the_validated_lan_ip(monkeypatch):
    resolve_to(monkeypatch, "192.168.4.1")
    assert stream_url_for("http://esp32cam.local") == "http://192.168.4.1:81/stream"
    assert validate_lan_http_url("http://esp32cam.local/whatever") == "http://192.168.4.1"


@pytest.mark.parametrize("addr", ["8.8.8.8", "0.0.0.0", "224.0.0.1"])
def test_public_unspecified_and_multicast_hosts_are_refused(monkeypatch, addr):
    resolve_to(monkeypatch, addr)
    with pytest.raises(ValueError):
        stream_url_for("http://camera.example")


@pytest.mark.parametrize("url", [
    "https://192.168.1.5",
    "ftp://192.168.1.5",
    "http://user:pw@192.168.1.5",
    "http://192.168.1.5/stream?x=1",
    "http://192.168.1.5:99999",
    "192.168.1.5",
])
def test_non_http_credentialed_or_malformed_urls_are_refused(monkeypatch, url):
    resolve_to(monkeypatch, "192.168.1.5")
    with pytest.raises(ValueError):
        stream_url_for(url)


def test_loopback_is_allowed_for_local_bench_tests(monkeypatch):
    resolve_to(monkeypatch, "127.0.0.1")
    assert stream_url_for("http://127.0.0.1:8081/stream") == "http://127.0.0.1:8081/stream"
