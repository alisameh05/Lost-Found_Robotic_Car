"""PROTOTYPE (unqualified Fixture): LAN-only URL validation for the ESP32-CAM (OV2640).

Only plain ``http://`` URLs without credentials whose host resolves exclusively to private,
loopback or link-local addresses are accepted. The validated host is pinned to the resolved IP so
a later DNS answer cannot redirect the connection to a public address.
"""

from __future__ import annotations

import ipaddress
import socket
import urllib.parse

ESP32_STREAM_PORT = 81


def _resolve_lan_ip(host: str, port: int) -> str:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Could not resolve camera host '{host}': {exc}") from exc
    addresses: list[str] = []
    for info in infos:
        addr = str(info[4][0]).split("%", 1)[0]
        ip = ipaddress.ip_address(addr)
        if ip.is_unspecified or ip.is_multicast or not (ip.is_private or ip.is_loopback or ip.is_link_local):
            raise ValueError(f"Refusing non-LAN IP address '{addr}' for camera URL.")
        addresses.append(addr)
    if not addresses:
        raise ValueError(f"Camera host '{host}' did not resolve to any address.")
    return addresses[0]


def _parse(raw_url: str) -> urllib.parse.SplitResult:
    text = raw_url.strip()
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme != "http" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Camera URL must be a plain http:// LAN address without credentials.")
    if parsed.query or parsed.fragment:
        raise ValueError("Camera URL must not contain a query or fragment.")
    try:
        _ = parsed.port  # raises ValueError for an invalid port
    except ValueError as exc:
        raise ValueError(f"Invalid camera URL port: {exc}") from exc
    return parsed


def _host_url(ip: str, port: int | None) -> str:
    host = f"[{ip}]" if ":" in ip else ip
    return f"http://{host}{f':{port}' if port and port != 80 else ''}"


def validate_lan_http_url(raw_url: str) -> str:
    """Return ``http://<lan-ip>[:port]`` for a LAN camera URL, dropping its path."""
    parsed = _parse(raw_url)
    ip = _resolve_lan_ip(parsed.hostname or "", parsed.port or 80)
    return _host_url(ip, parsed.port)


def stream_url_for(raw_url: str) -> str:
    """MJPEG stream URL for a camera base URL or an explicit stream URL.

    ``http://192.168.1.152`` -> ``http://192.168.1.152:81/stream`` (firmware
    ``esp32_cam_serial_terminal`` and Arduino ``CameraWebServer`` serve MJPEG on port 81).
    A URL with an explicit path is used as given; a URL with only a custom port gets ``/stream``.
    """
    parsed = _parse(raw_url)
    ip = _resolve_lan_ip(parsed.hostname or "", parsed.port or 80)
    path = parsed.path.rstrip("/")
    if path and path != "/capture":
        return f"{_host_url(ip, parsed.port)}{path}"
    if parsed.port and parsed.port != 80:
        return f"{_host_url(ip, parsed.port)}/stream"
    return f"{_host_url(ip, ESP32_STREAM_PORT)}/stream"


def capture_url_for(raw_url: str) -> str:
    """Single-frame ``/capture`` URL for the same camera.

    The stock firmware serves ``/capture`` on port 80 next to ``:81/stream``, so a URL on the
    stream port maps back to port 80; any other custom port is kept.
    """
    parsed = _parse(raw_url)
    ip = _resolve_lan_ip(parsed.hostname or "", parsed.port or 80)
    port = None if parsed.port in (None, 80, ESP32_STREAM_PORT) else parsed.port
    return f"{_host_url(ip, port)}/capture"
