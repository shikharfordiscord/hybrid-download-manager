"""
browser_interceptor.py — Authenticated Local HTTP Listener for Browser Extensions
===============================================================================
Provides a hardened local HTTP daemon (127.0.0.1:6801) that:
  1. Validates Host (127.0.0.1 / localhost) and Origin (browser extensions only; no '*' CORS).
  2. Requires a per-session token (X-HyDownload-Token) verified in constant time.
  3. Accepts only http://, https://, and magnet: URIs.
  4. Waits for synchronous acceptance from the queue worker before returning 200 OK.
"""

from __future__ import annotations

import hmac
import json
import logging
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional
from urllib.parse import urlparse

from app_state import APP_VERSION

logger = logging.getLogger(__name__)

DEFAULT_PORT = 6801
EXTENSION_ORIGIN = "chrome-extension://pollnpejdakndicocekdpojibomkkllg"
ALLOWED_DOWNLOAD_SCHEMES = ("http", "https", "magnet")


class InterceptorHandler(BaseHTTPRequestHandler):
    """Handles authenticated requests from browser extensions or single-instance CLI."""

    timeout = 6

    def log_message(self, format, *args):
        return

    def _allowed_hosts(self) -> set[str]:
        port = self.server.server_address[1]
        return {f"127.0.0.1:{port}", f"localhost:{port}", "127.0.0.1", "localhost"}

    def _is_valid_host(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        return len(self.headers.get_all("Host", [])) == 1 and host in self._allowed_hosts()

    def _is_allowed_origin(self) -> tuple[bool, Optional[str]]:
        if len(self.headers.get_all("Origin", [])) > 1:
            return False, None
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            # Non-browser clients (e.g. single-instance CLI forwarding) omit Origin
            return True, None
        if origin == EXTENSION_ORIGIN:
            return True, origin
        return False, None

    def _send_cors_headers(self, origin: Optional[str]):
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers", "Content-Type, X-HyDownload-Proof, X-HyDownload-Token, X-HyDownload-Source"
        )

    def _send_json(self, code: int, payload: dict, origin: Optional[str] = None):
        self.send_response(code)
        self.send_header("Cache-Control", "no-store")
        self._send_cors_headers(origin)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode("utf-8"))

    def _is_authorized(self) -> bool:
        expected = getattr(self.server, "session_token", "") or ""
        supplied = (self.headers.get("X-HyDownload-Token") or "").strip()
        if not expected or not supplied or len(self.headers.get_all("X-HyDownload-Token", [])) != 1:
            return False
        return hmac.compare_digest(expected.encode(), supplied.encode())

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

        if self.path.startswith("/proof/"):
            nonce = self.path[7:]
            if len(nonce) != 32 or not nonce.isalnum():
                self._send_json(400, {"error": "Invalid challenge"})
                return
            key = self.server.pairing_token.encode()
            supplied = self.headers.get("X-HyDownload-Proof", "").encode()
            expected = hmac.digest(key, f"client:{nonce}".encode(), "sha256").hex().encode()
            if not hmac.compare_digest(supplied, expected):
                self._send_json(401, {"error": "Pairing required"}, origin)
                return
            session = self.server.session
            digest = hmac.digest(key, f"server:{nonce}:{session}".encode(), "sha256").hex()
            self._send_json(200, {"proof": digest, "session": session}, origin)
            return
        if not self._is_authorized():
            self._send_json(401, {"error": "Session required"}, origin)
            return
        if self.path in ("/ping", "/status", "/"):
            self._send_json(
                200,
                {
                    "status": "online",
                    "service": "hydownload managers Interceptor",
                    "version": APP_VERSION,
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
            if scheme not in ALLOWED_DOWNLOAD_SCHEMES or (
                scheme == "magnet" and not url.lower().startswith("magnet:?")
            ):
                self._send_json(400, {"error": f"Unsupported URL scheme: {scheme or 'none'}"}, origin=origin)
                return

            if scheme in ("http", "https") and (not parsed.hostname or parsed.username is not None):
                self._send_json(400, {"error": "Invalid URL"}, origin)
                return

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
                self._send_json(200, {"status": "queued", "message": msg}, origin=origin)
            else:
                self._send_json(422, {"error": msg or "Download rejected"}, origin=origin)

        except (ValueError, UnicodeError):
            self._send_json(400, {"error": "Malformed JSON"}, origin=origin)
        except Exception as e:
            logger.error("Add request failed (%s)", type(e).__name__)
            self._send_json(500, {"error": "Unable to handle request"}, origin=origin)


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
            self._server.session = secrets.token_hex(32)
            self._server.session_token = hmac.digest(
                self.pairing_token.encode(), f"session:{self._server.session}".encode(), "sha256"
            ).hex()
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
