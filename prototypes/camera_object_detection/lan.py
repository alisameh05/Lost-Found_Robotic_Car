"""PROTOTYPE (unqualified Fixture): LAN-only URL validation shared by the camera helpers."""

from __future__ import annotations

import ipaddress
import socket
import urllib.parse


def validate_lan_http_url(raw_url: str) -> str:
    """Allow only local/LAN HTTP URLs so the prototype proxy cannot target public hosts.

    Returns ``http://host[:port]`` with any path, query and credentials removed.
    """
    text = raw_url.strip().rstrip("/")
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme != "http" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Camera base URL must be a plain http:// LAN address without credentials.")
    host = parsed.hostname
    try:
        infos = socket.getaddrinfo(host, parsed.port or 80, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Could not resolve camera host '{host}': {exc}") from exc
    for info in infos:
        addr = str(info[4][0]).split("%", 1)[0]
        ip = ipaddress.ip_address(addr)
        if not (ip.is_private or ip.is_loopback or ip.is_link_local):
            raise ValueError(f"Refusing non-LAN IP address '{addr}' for camera URL.")
    port_part = f":{parsed.port}" if parsed.port else ""
    return f"http://{host}{port_part}"


def stream_url_for(raw_url: str) -> str:
    """Return the MJPEG stream URL for a camera base URL or an explicit stream URL.

    ``http://192.168.1.152`` becomes ``http://192.168.1.152:81/stream`` (the
    ``esp32_cam_serial_terminal`` firmware serves MJPEG on port 81). A URL that already has
    a path, for example ``http://192.168.1.152:81/stream``, is validated and used as given.
    """
    text = raw_url.strip()
    parsed = urllib.parse.urlsplit(text)
    base = validate_lan_http_url(text)
    path = parsed.path.rstrip("/")
    if path:
        return f"{base}{path}"
    if parsed.port:
        return f"{base}/stream"
    return f"{base}:81/stream"
