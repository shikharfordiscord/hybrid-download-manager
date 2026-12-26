"""
browser_bridge.py — Thread-Safe Qt Bridge for Authenticated Browser Interception
================================================================================
Owns BrowserInterceptorServer, performs synchronous Qt main-thread acknowledgment
via pyqtSignal + threading.Event, sanitizes HTTP headers, and emits a clean
`download_accepted` / `download_rejected` signal pair back to MainWindow.
"""

from __future__ import annotations

import logging
import threading
from concurrent.futures import Future
from pathlib import Path
from typing import Callable

from PyQt6.QtCore import QObject, pyqtSignal, pyqtSlot

from browser_interceptor import DEFAULT_PORT, BrowserInterceptorServer
from download_controller import DownloadController
from hydownload.browser.handoff import options_for

logger = logging.getLogger(__name__)


class BrowserDownloadBridge(QObject):
    """Bridges HTTP /add requests from BrowserInterceptorServer onto the Qt main thread."""

    _browser_download = pyqtSignal(dict, object, object)
    download_accepted = pyqtSignal(str, str, str)  # (gid, source_url, display_name)
    download_rejected = pyqtSignal(str, str)  # (source_url, error_message)

    def __init__(
        self,
        controller: DownloadController,
        get_download_dir: Callable[[], Path],
        pairing_token: str,
        port: int = DEFAULT_PORT,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._ctrl = controller
        self._get_download_dir = get_download_dir
        self._browser_download.connect(self._handle_on_main_thread)
        self.server = BrowserInterceptorServer(
            port=port,
            on_download=self._on_http_interception,
            pairing_token=pairing_token,
        )

    @property
    def port(self) -> int:
        return self.server.port

    @property
    def bound_port(self) -> int:
        return self.server.bound_port

    @property
    def is_running(self) -> bool:
        return self.server.is_running

    @property
    def pairing_token(self) -> str:
        return self.server.pairing_token

    def start(self) -> "BrowserDownloadBridge":
        self.server.start()
        return self

    def stop(self) -> None:
        self.server.stop()

    def _on_http_interception(self, data: dict) -> tuple[bool, str]:
        """Called on HTTP server thread; blocks until Qt main thread accepts or rejects."""
        ack = threading.Event()
        result: dict = {"ok": False, "msg": "Timed out waiting for UI", "claim": Future()}
        self._browser_download.emit(data, ack, result)
        if not ack.wait(timeout=5.0) and not result["claim"].cancel():
            ack.wait()
        return bool(result.get("ok")), str(result.get("msg", ""))

    @pyqtSlot(dict, object, object)
    def _handle_on_main_thread(self, data: dict, ack: threading.Event, result: dict) -> None:
        url = str(data.get("url") or "").strip()
        fname = str(data.get("filename") or "").strip()
        if "claim" in result and not result["claim"].set_running_or_notify_cancel():
            return
        options = options_for(data)
        options["_browser"] = True
        try:
            dl = self._ctrl.add(url, download_dir=self._get_download_dir(), options=options)
            result["ok"] = True
            result["msg"] = f"queued:{dl.gid}"
            ack.set()
            self.download_accepted.emit(dl.gid, url, fname or dl.name)
        except Exception as e:
            logger.error("Failed to add intercepted download (%s)", type(e).__name__)
            result["ok"] = False
            result["msg"] = "Queue rejected request"
            ack.set()
            self.download_rejected.emit(url, str(e))
