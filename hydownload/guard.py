"""Shared transfer policy. Only the offline fixture explicitly opts into loopback."""
from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import ssl
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

import certifi

MAX_BYTES = 4 * 1024**4
MAX_META = 8 * 1024**2
BAD = re.compile(r'[<>:"/\\|?*%\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]')
DEVICE = re.compile(r'^(?:con|prn|aux|nul|conin\$|conout\$|clock\$|com[0-9¹²³]|lpt[0-9¹²³])(?: *\.|$)', re.I)
TLS = ssl.create_default_context(cafile=certifi.where())


def filename(value: str) -> str:
    value = BAD.sub("_", unicodedata.normalize("NFC", value)).strip(" .")
    value = value.encode("utf8")[:210].decode("utf8", "ignore").rstrip(" .") or "download"
    if DEVICE.match(value) or value.startswith("-") or value.lower().endswith(".aria2"):
        value = "_" + value + ".download"
    return value


def target(root: Path, name: str, resume=False) -> Path:
    """Choose a fresh target, including the control file in collision checks."""
    root = root.resolve()
    leaf = filename(name)
    stem, ext = Path(leaf).stem, Path(leaf).suffix
    for n in range(10000):
        path = root / (leaf if not n else f"{stem} ({n}){ext}")
        control = Path(str(path) + ".aria2")
        if any(p.is_symlink() or p.parent != root for p in (path, control)):
            raise ValueError("Unsafe output path")
        if not path.exists() and not control.exists():
            return path
        if resume and not n and all(p.is_file() and p.stat().st_nlink == 1 for p in (path, control)):
            return path
    raise ValueError("Choose a different output folder")


def allowed_ip(ip: str, local=False) -> bool:
    addr = ipaddress.ip_address(ip)
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        elif addr.sixtofour or addr.teredo or addr in ipaddress.ip_network("64:ff9b::/96"):
            return False
    return (local and addr.is_loopback) or (addr.is_global and not addr.is_multicast and not addr.is_reserved)


def web_url(url: str, local=False):
    if len(url) > 16384 or "\\" in url or any(ord(c) < 33 or ord(c) == 127 for c in url):
        raise ValueError("Invalid URL")
    p = urlsplit(url)
    host = p.hostname
    if (p.scheme not in ("http", "https") or not host or p.username is not None
            or "%" in host or p.port == 0 or host.lower().rstrip(".").endswith(".local")):
        raise ValueError("A public HTTP(S) URL is required")
    if not local and host.rstrip(".") == "localhost":
        raise ValueError("Local destinations are disabled")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return p
    if not allowed_ip(host, local):
        raise ValueError("Non-public IP address")
    return p


def dial(address, timeout, source_address=None, *, local=False):
    # Use the exact address checked, without a second DNS lookup in connect().
    error = OSError("No public address")
    for family, kind, proto, _, addr in socket.getaddrinfo(address[0], address[1], type=socket.SOCK_STREAM)[:8]:
        if not allowed_ip(str(addr[0]), local):
            continue
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(timeout)
            sock.connect(addr)
            return sock
        except OSError as exc:
            sock.close()
            error = exc
    raise error


def connection(url, timeout=15, local=False):
    p = web_url(url, local)
    conn: http.client.HTTPConnection
    if p.scheme == "https":
        conn = http.client.HTTPSConnection(p.hostname, p.port, timeout=timeout, context=TLS)
    else:
        conn = http.client.HTTPConnection(p.hostname, p.port, timeout=timeout)
    setattr(conn, "_create_connection", lambda *args: dial(*args, local=local))
    return conn
