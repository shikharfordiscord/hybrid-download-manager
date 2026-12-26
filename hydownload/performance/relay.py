"""Scoped loopback relay for pinned HTTP connections and bounded redirects."""
from __future__ import annotations

import re
import secrets
import socket
import threading
from contextlib import closing
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit
from weakref import finalize

from hydownload.guard import MAX_BYTES, MAX_META, connection, target, web_url

from .policy import address


def _origin(url):
    parsed = urlsplit(url)
    if parsed.username is not None or "\\" in parsed.netloc:
        raise ValueError("Invalid authenticated origin")
    return parsed.scheme, parsed.hostname, address(url)[1]


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def setup(self):
        super().setup()
        self.connection.settimeout(15)
        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def log_message(self, *args):
        pass  # Never log capabilities, headers or origin responses.

    def do_GET(self):
        key_path, _, query = self.path.partition("?")
        resource = self.server.resources.get(key_path)
        if (resource is None or self.headers.get("Host") != self.server.authority
                or self.headers.get("Origin") is not None):
            self.send_error(404)
            return
        url, headers, root, forced = resource
        limit = MAX_META if unquote(urlsplit(url).path).lower().endswith(".torrent") else MAX_BYTES
        tracker = root is None
        if tracker:
            limit = 1024 * 1024
            url += ("&" if "?" in url else "?") + query
        sent = False
        try:
            request = dict(headers)
            request["User-Agent"] = "HyDownload/4.0"
            if self.headers.get("Range"):
                request["Range"] = self.headers["Range"]
            request["Accept-Encoding"] = "identity"
            for _ in range(6):
                p = urlsplit(url)
                path = (p.path or "/") + ("?" + p.query if p.query else "")
                with closing(connection(url, timeout=5 if tracker else 15, local=self.server.local)) as conn:
                    conn.request(self.command, path, headers=request)
                    with conn.getresponse() as response:
                        if response.status in (301, 302, 303, 307, 308):
                            location = response.getheader("Location")
                            if not location:
                                raise ValueError
                            new = urljoin(url, location)
                            if ((headers or tracker) and _origin(url) != _origin(new)) or (
                                p.scheme == "https" and urlsplit(new).scheme != "https"
                            ):
                                raise ValueError
                            url = new
                            continue
                        if response.status not in (200, 206):
                            self.send_error(response.status if 400 <= response.status < 600 else 403)
                            return
                        if (unquote(p.path).lower().endswith(".torrent")
                                or response.headers.get_content_type() == "application/x-bittorrent"
                                or str(response.headers.get_filename() or "").lower().endswith(".torrent")):
                            limit = min(limit, MAX_META)
                        length = response.getheader("Content-Length")
                        if length is not None and (not length.isdigit() or response.chunked):
                            raise ValueError
                        ranges = response.getheader("Content-Range", "")
                        if length is not None and not 0 <= int(length) <= limit:
                            raise ValueError
                        if response.status == 206:
                            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", ranges)
                            if not match:
                                raise ValueError
                            start, end, total = map(int, match.groups())
                            if not 0 <= start <= end < total <= limit or (length and int(length) != end - start + 1):
                                raise ValueError
                        if response.length is None and self.command == "GET" and (tracker or limit == MAX_META):
                            # Validate short, unknown-length metadata before releasing it.
                            body = response.read(limit + 1)
                            if len(body) > limit:
                                raise ValueError
                            self.send_response(response.status)
                            if ranges:
                                self.send_header("Content-Range", ranges)
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)
                            return
                        if root is not None and not forced and response.headers.get_filename():
                            with self.server.lock:
                                if key_path not in self.server.names:
                                    self.server.names[key_path] = target(root, response.headers.get_filename()).name
                                name = self.server.names[key_path]
                        else:
                            name = ""
                        self.send_response(response.status)
                        if name:
                            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(name))
                        for key in ("Content-Length", "Content-Range", "Accept-Ranges"):
                            value = response.getheader(key)
                            if value and "\r" not in value and "\n" not in value:
                                self.send_header(key, value)
                        self.end_headers()
                        sent = True
                        if self.command == "GET":
                            if response.length is not None:
                                # Deliver the first bytes promptly so aria2 can schedule ranges.
                                buf = memoryview(bytearray(64 * 1024))
                                self.wfile.write(response.read1(16384))
                                while count := response.readinto(buf):
                                    self.wfile.write(buf[:count])
                            else:
                                remaining = limit
                                while chunk := response.read(64 * 1024):
                                    remaining -= len(chunk)
                                    if remaining < 0:
                                        self.connection.close()
                                        return
                                    self.wfile.write(chunk)
                        return
            raise ValueError
        except (ValueError, OSError, HTTPException, TypeError):
            if not sent:
                self.send_error(403)

    do_HEAD = do_GET


class _Server(ThreadingHTTPServer):
    request_queue_size = 32
    authority: str
    local: bool
    lock: threading.Lock
    names: dict[str, str]
    resources: dict[str, tuple[str, dict, Path | None, bool]]

    def handle_error(self, request, client_address):
        # A cancelled segment or failed upstream must never print a traceback.
        request.close()


class CredentialRelay:
    def __init__(self, local=False):
        self.server = _Server(("127.0.0.1", 0), _Handler)
        self.server.authority = f"127.0.0.1:{self.server.server_port}"
        self.server.resources = {}
        self.server.local = local
        self.server.names = {}
        self.server.lock = threading.Lock()
        self.worker = threading.Thread(target=self.server.serve_forever, args=(.1,),
                                       daemon=True, name="HyDownload-auth")
        self.worker.start()
        self._shutdown = finalize(self, self._stop, self.server, self.worker)

    def register(self, source: str, options: dict) -> str:
        web_url(source, self.server.local)
        if any(options.get(k) for k in ("all-proxy", "http-proxy", "https-proxy")):
            raise ValueError("Custom proxies are unsupported for authenticated transfers")
        headers = {}
        if options.get("referer"):
            headers["Referer"] = options.pop("referer")
        raw = options.pop("header", [])
        for line in ([raw] if isinstance(raw, str) else raw):
            key, sep, value = line.partition(":")
            if not sep or key.lower() in ("host", "proxy-authorization", "content-length",
                                           "connection", "transfer-encoding"):
                raise ValueError("Unsupported download header")
            headers[key] = value.strip()
        if any("\r" in k+v or "\n" in k+v for k, v in headers.items()):
            raise ValueError("Invalid header")
        root = Path(options["dir"])
        forced = bool(options.get("out"))
        raw_name = options.get("out") or unquote(urlsplit(source).path.rsplit("/", 1)[-1])
        name = target(root, raw_name, resume=forced and options.get("auto-file-renaming") == "false").name
        if forced:
            options["out"] = name
        path = f"/{secrets.token_urlsafe(32)}/{quote(name)}"
        self.server.resources[path] = (source, headers, root, forced)
        options["no-proxy"] = "127.0.0.1"
        return f"http://{self.server.authority}{path}"

    def tracker(self, url):
        web_url(url, self.server.local)
        path = f"/{secrets.token_urlsafe(32)}/announce"
        self.server.resources[path] = (url, {}, None, True)
        return f"http://{self.server.authority}{path}"

    def revoke(self, url):
        self.server.names.pop(urlsplit(url).path, None)
        self.server.resources.pop(urlsplit(url).path, None)

    def close(self):
        self._shutdown()

    @staticmethod
    def _stop(server, worker):
        server.resources.clear()
        server.shutdown()
        server.server_close()
        worker.join(timeout=1)
