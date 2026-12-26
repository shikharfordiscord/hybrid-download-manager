"""Deterministic HTTP origin for LAN-free benchmarks and integration tests."""

from __future__ import annotations

import random
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

MIB = 1024**2
CHUNK_SIZE = 64 * 1024
OFFLINE_ARIA2_ARGS = (
    "--no-conf=true",
    "--no-netrc=true",
    "--enable-dht=false",
    "--enable-dht6=false",
    "--bt-enable-lpd=false",
    "--enable-peer-exchange=false",
    "--bt-tracker=",
    "--all-proxy=",
)


def deterministic_bytes(size: int) -> bytes:
    return random.Random(20261225).randbytes(size)


@dataclass(frozen=True)
class Route:
    body: bytes
    ranges: bool = True
    bytes_per_second: int = 0
    delay: float = 0
    status: int = 200
    filename: str = ""
    redirect_to: str = ""
    response_headers: tuple[tuple[str, str], ...] = ()
    required_headers: tuple[tuple[str, str], ...] = ()


class LocalOrigin:
    """Serve known bytes, optionally throttling connections or the whole origin."""

    def __init__(self, aggregate_bytes_per_second: int = 0, ssl_context=None):
        self.routes: dict[str, Route] = {}
        self._lock = threading.Lock()
        self._aggregate_rate = aggregate_bytes_per_second
        self._aggregate_next = 0.0
        self._requests: list[tuple[str, str, str, int]] = []
        self._active: Counter[str] = Counter()
        self._peak: Counter[str] = Counter()
        self._peak_by_parent: Counter[str] = Counter()
        self._peak_parallel_files = 0
        self._bytes_sent: Counter[str] = Counter()
        origin = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def handle(self):
                try:
                    super().handle()
                except ConnectionResetError:
                    # aria2 can close an HTTP segment before the socket's next request.
                    pass

            def do_GET(self):
                origin._serve(self)

            def do_HEAD(self):
                origin._serve(self)

            def log_message(self, *_args):
                pass

        class OriginServer(ThreadingHTTPServer):
            # Queue an entire 16-connection burst plus foreground traffic.
            # The standard server backlog can otherwise drop parallel starts.
            request_queue_size = 64

        self._server = OriginServer(("127.0.0.1", 0), Handler)
        self._scheme = "https" if ssl_context is not None else "http"
        if ssl_context is not None:
            self._server.socket = ssl_context.wrap_socket(self._server.socket, server_side=True)
        self._thread = threading.Thread(target=self._server.serve_forever, args=(0.05,), daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_args):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()

    def url(self, path: str) -> str:
        return f"{self._scheme}://127.0.0.1:{self._server.server_port}{path}"

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "requests": list(self._requests),
                "peak_connections": dict(self._peak),
                "peak_parallel_by_parent": dict(self._peak_by_parent),
                "peak_parallel_files": self._peak_parallel_files,
                "bytes_sent": dict(self._bytes_sent),
            }

    def _serve(self, request: BaseHTTPRequestHandler) -> None:
        path = urlsplit(request.path).path
        route = self.routes.get(path, Route(b"", status=404))
        header = request.headers.get("Range", "")
        start, end = 0, len(route.body) - 1
        status = route.status
        if any(request.headers.get(name) != value for name, value in route.required_headers):
            status = 403
        if status == 200 and header and route.ranges:
            match = re.fullmatch(r"bytes=(\d+)-(\d*)", header)
            if match:
                start = int(match[1])
                end = min(int(match[2]), end) if match[2] else end
                status = 206 if start <= end else 416
            else:
                status = 416

        send_body = request.command == "GET" and status in (200, 206)
        with self._lock:
            self._requests.append((path, request.command, header, status))
            if send_body:
                self._active[path] += 1
                self._peak[path] = max(self._peak[path], self._active[path])
                self._peak_parallel_files = max(self._peak_parallel_files, len(self._active))
                parent = path.rsplit("/", 1)[0]
                active_in_parent = sum(p.rsplit("/", 1)[0] == parent for p in self._active)
                self._peak_by_parent[parent] = max(self._peak_by_parent[parent], active_in_parent)

        try:
            if route.delay:
                time.sleep(route.delay)
            request.send_response(status)
            request.send_header("Content-Length", str(end - start + 1 if status in (200, 206) else 0))
            if route.ranges and status in (200, 206):
                request.send_header("Accept-Ranges", "bytes")
            if status == 206:
                request.send_header("Content-Range", f"bytes {start}-{end}/{len(route.body)}")
            elif status == 416:
                request.send_header("Content-Range", f"bytes */{len(route.body)}")
            if route.filename:
                request.send_header("Content-Disposition", f'attachment; filename="{route.filename}"')
            if route.redirect_to:
                request.send_header("Location", route.redirect_to)
            for name, value in route.response_headers:
                request.send_header(name, value)
            request.end_headers()
            if send_body:
                self._write_body(request, path, route, start, end)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            if send_body:
                with self._lock:
                    self._active[path] -= 1
                    if not self._active[path]:
                        del self._active[path]

    def _write_body(self, request, path, route, start, end):
        next_write = time.monotonic()
        body = memoryview(route.body)
        for offset in range(start, end + 1, CHUNK_SIZE):
            chunk = body[offset : min(offset + CHUNK_SIZE, end + 1)]
            if route.bytes_per_second:
                next_write += len(chunk) / route.bytes_per_second
            send_at = next_write
            if self._aggregate_rate:
                with self._lock:
                    self._aggregate_next = max(self._aggregate_next, time.monotonic())
                    self._aggregate_next += len(chunk) / self._aggregate_rate
                    send_at = max(send_at, self._aggregate_next)
            remaining = send_at - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
            request.wfile.write(chunk)
            with self._lock:
                self._bytes_sent[path] += len(chunk)
