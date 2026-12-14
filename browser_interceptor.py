"""
browser_interceptor.py — Authenticated Local HTTP Listener for Browser Extensions
===============================================================================
Provides a hardened local HTTP daemon (127.0.0.1:6801) that:
  1. Validates Host (127.0.0.1 / localhost) and Origin (browser extensions only; no '*' CORS).
  2. Requires a pairing token (X-HyDownload-Token) verified in constant time.
  3. Accepts only http://, https://, and magnet: URIs (plus .torrent paths from CLI with token).
  4. Waits for synchronous acceptance from the Qt main thread before returning 200 OK.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

DEFAULT_PORT = 6801
ALLOWED_EXTENSION_SCHEMES = ("chrome-extension://", "edge-extension://", "moz-extension://")
ALLOWED_DOWNLOAD_SCHEMES = ("http", "https", "magnet")


class InterceptorHandler(BaseHTTPRequestHandler):
    """Handles authenticated requests from browser extensions or single-instance CLI."""

    def log_message(self, format, *args):
        logger.debug("%s - - [%s] %s", self.address_string(), self.log_date_time_string(), format % args)

    def _allowed_hosts(self) -> set[str]:
        port = self.server.server_address[1]
        return {f"127.0.0.1:{port}", f"localhost:{port}", "127.0.0.1", "localhost"}

    def _is_valid_host(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        return host in self._allowed_hosts()

    def _is_allowed_origin(self) -> tuple[bool, Optional[str]]:
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            # Non-browser clients (e.g. single-instance CLI forwarding) omit Origin
            return True, None
        if origin.lower().startswith(ALLOWED_EXTENSION_SCHEMES):
            return True, origin
        return False, None

    def _send_cors_headers(self, origin: Optional[str]):
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-HyDownload-Token, X-HyDownload-Source")

    def _send_json(self, code: int, payload: dict, origin: Optional[str] = None):
        self.send_response(code)
        self._send_cors_headers(origin)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode("utf-8"))

    def _is_authorized(self) -> bool:
        expected = getattr(self.server, "pairing_token", "") or ""
        supplied = (self.headers.get("X-HyDownload-Token") or "").strip()
        if not expected or not supplied:
            return False
        return hmac.compare_digest(expected, supplied)

    def do_OPTIONS(self):
        if not self._is_valid_host():
            self._send_json(403, {"error": "Invalid Host header"})
            return
        ok_origin, origin = self._is_allowed_origin()
        if not ok_origin:
            self._send_json(403, {"error": "Origin not allowed"})
            return
        self.send_response(204)
        self._send_cors_headers(origin)
        self.end_headers()

    def do_GET(self):
        if not self._is_valid_host():
            self._send_json(403, {"error": "Invalid Host header"})
            return
        ok_origin, origin = self._is_allowed_origin()
        if not ok_origin:
            self._send_json(403, {"error": "Origin not allowed"})
            return

        if self.path in ("/ping", "/status", "/"):
            self._send_json(
                200,
                {
                    "status": "online",
                    "service": "hydownload managers Interceptor",
                    "version": "2.0.0",
                    "authenticated": self._is_authorized(),
                },
                origin=origin,
            )
        else:
            self._send_json(404, {"error": "Not found"}, origin=origin)

    def _drain_body(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            if 0 < length <= 1024 * 1024:
                self.rfile.read(length)
        except Exception:
            pass

    def do_POST(self):
        if not self._is_valid_host():
            self._drain_body()
            self._send_json(403, {"error": "Invalid Host header"})
            return
        ok_origin, origin = self._is_allowed_origin()
        if not ok_origin:
            self._drain_body()
            self._send_json(403, {"error": "Origin not allowed"})
            return

        if self.path != "/add":
            self._drain_body()
            self._send_json(404, {"error": "Not found"}, origin=origin)
            return

        if not self._is_authorized():
            self._drain_body()
            self._send_json(401, {"error": "Invalid or missing pairing token"}, origin=origin)
            return

        try:
            content_length = int(self.headers.get("Content-Length", 0))
            if content_length <= 0 or content_length > 1024 * 1024:
                self._send_json(400, {"error": "Invalid Content-Length"}, origin=origin)
                return

            body = self.rfile.read(content_length).decode("utf-8")
            data = json.loads(body) if body else {}
            if not isinstance(data, dict):
                self._send_json(400, {"error": "Expected JSON object"}, origin=origin)
                return

            url = str(data.get("url") or "").strip()
            if not url:
                self._send_json(400, {"error": "Missing 'url' parameter"}, origin=origin)
                return

            parsed = urlparse(url)
            scheme = parsed.scheme.lower()
            is_cli = (self.headers.get("X-HyDownload-Source") or "").strip().lower() == "cli"
            is_local_torrent = is_cli and url.lower().endswith(".torrent") and Path(url).expanduser().is_file()

            if scheme not in ALLOWED_DOWNLOAD_SCHEMES and not is_local_torrent:
                self._send_json(400, {"error": f"Unsupported URL scheme: {scheme or 'none'}"}, origin=origin)
                return

            logger.info("Authenticated /add request: %s (name: %s)", url[:80], data.get("filename"))

            cb = getattr(self.server, "on_download_received", None)
            if cb is None:
                self._send_json(503, {"error": "Download handler unavailable"}, origin=origin)
                return

            result = cb(data)
            if isinstance(result, tuple):
                accepted, msg = result
            else:
                accepted, msg = (True, "queued")

            if accepted:
                self._send_json(200, {"status": "queued", "url": url, "message": msg}, origin=origin)
            else:
                self._send_json(422, {"error": msg or "Download rejected"}, origin=origin)

        except json.JSONDecodeError:
            self._send_json(400, {"error": "Malformed JSON"}, origin=origin)
        except Exception as e:
            logger.error("Error processing /add request: %s", e)
            self._send_json(500, {"error": str(e)}, origin=origin)


class ReusableHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class BrowserInterceptorServer:
    """Manages the authenticated background HTTP server lifecycle."""

    def __init__(
        self,
        port: int = DEFAULT_PORT,
        on_download: Optional[Callable[[dict], tuple[bool, str] | None]] = None,
        pairing_token: Optional[str] = None,
    ):
        self.port = port
        self.on_download = on_download
        self.pairing_token = pairing_token or secrets.token_urlsafe(32)
        self._server: Optional[ReusableHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._running = False

    @property
    def bound_port(self) -> int:
        if self._server:
            return int(self._server.server_address[1])
        return self.port

    def start(self) -> "BrowserInterceptorServer":
        if self._running:
            return self

        try:
            self._server = ReusableHTTPServer(("127.0.0.1", self.port), InterceptorHandler)
            self._server.on_download_received = self.on_download
            self._server.pairing_token = self.pairing_token
            self._running = True
            self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
            self._thread.start()
            logger.info("Browser interceptor listener active on http://127.0.0.1:%d", self.bound_port)
        except OSError as e:
            logger.warning("Could not bind browser interceptor to port %d: %s", self.port, e)
            self._running = False
        return self

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        try:
            if self._server:
                self._server.shutdown()
                self._server.server_close()
        except Exception:
            pass
        logger.info("Browser interceptor listener stopped.")

    @property
    def is_running(self) -> bool:
        return self._running
