"""
clipboard_monitor.py — QTimer-Driven Clipboard URL & Magnet Detector
====================================================================
Polls the system clipboard at a configurable interval and emits `link_detected(str)`
when a new magnet: URI or downloadable URL is copied.
"""

from __future__ import annotations

from PyQt6.QtCore import QObject, QTimer, pyqtSignal
from PyQt6.QtWidgets import QApplication

from app_state import is_clipboard_download_url


class ClipboardMonitor(QObject):
    """Watches the system clipboard on a QTimer and emits `link_detected(str)`."""

    link_detected = pyqtSignal(str)

    def __init__(self, parent: QObject | None = None, interval_ms: int = 1500, enabled: bool = True) -> None:
        super().__init__(parent)
        self._enabled: bool = enabled
        self._known_text: str = ""
        self._timer = QTimer(self)
        self._timer.setInterval(interval_ms)
        self._timer.timeout.connect(self.check_now)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        self._enabled = bool(value)

    def start(self) -> None:
        if not self._timer.isActive():
            self._timer.start()

    def stop(self) -> None:
        if self._timer.isActive():
            self._timer.stop()

    def check_now(self) -> None:
        if not self._enabled:
            return
        cb = QApplication.clipboard()
        if cb is None:
            return
        text = cb.text().strip()
        if not text or text == self._known_text:
            return
        self._known_text = text

        if is_clipboard_download_url(text):
            self.link_detected.emit(text)
