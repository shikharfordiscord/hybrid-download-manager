"""Per-user single-instance activation and file-open forwarding."""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic, sleep
from uuid import NAMESPACE_URL, uuid4, uuid5

from PyQt6.QtCore import QLockFile, QObject, QTimer, pyqtSignal
from PyQt6.QtNetwork import QLocalServer, QLocalSocket

MAX_MESSAGE = 256 * 1024


class SingleInstance(QObject):
    open_requested = pyqtSignal(list)

    def __init__(self, state_dir: Path):
        super().__init__()
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock = QLockFile(str(state_dir / "hydownload-window.lock"))
        self.lock.setStaleLockTime(0)
        self._credential_path = state_dir / "hydownload-window-credential"
        self.socket_name = "HyDownload-" + uuid5(NAMESPACE_URL, str(state_dir.resolve())).hex
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.server.newConnection.connect(self._accept_connections)
        self._primary = False
        self._credential = ""
        self._seen: dict[str, None] = {}

    def start_owner(self) -> bool:
        self._primary = self.lock.tryLock(0)
        if not self._primary:
            if self.lock.error() != QLockFile.LockError.LockFailedError:
                raise OSError(f"Could not open the application lock ({self.lock.error().name}).")
            return False
        try:
            self._credential = secrets.token_urlsafe(32)
            self._publish_credential()
            QLocalServer.removeServer(self.socket_name)
            if not self.server.listen(self.socket_name):
                raise OSError(self.server.errorString())
        except OSError:
            self.lock.unlock()
            self._primary = False
            raise
        return True

    def _publish_credential(self):
        # macOS does not enforce socket file permission bits.
        with NamedTemporaryFile("w", dir=self._credential_path.parent, delete=False) as file:
            file.write(self._credential)
        try:
            os.replace(file.name, self._credential_path)
        finally:
            Path(file.name).unlink(missing_ok=True)

    def forward(self, uris: list[str]) -> bool:
        """Retry the same batch identifier if startup or acknowledgement is delayed."""
        if len(uris) > 512:
            return False
        key = uuid4().hex
        deadline = monotonic() + 3.0
        while monotonic() < deadline:
            try:
                credential = self._credential_path.read_text(encoding="ascii")
            except OSError:
                sleep(.05)
                continue
            request = json.dumps({"id": key, "uris": uris, "credential": credential}).encode("utf-8") + b"\n"
            if len(request) > MAX_MESSAGE:
                return False
            socket = QLocalSocket()
            socket.connectToServer(self.socket_name)
            try:
                if socket.state() != QLocalSocket.LocalSocketState.ConnectedState and not socket.waitForConnected(200):
                    continue
                socket.write(request)
                reply = bytearray()
                while monotonic() < deadline:
                    reply.extend(socket.readAll().data())
                    if b"\n" in reply:
                        if reply == b"ok\n":
                            return True
                        break
                    if not socket.waitForReadyRead(200):
                        break
            finally:
                socket.abort()
                if monotonic() < deadline:
                    sleep(.05)
        return False

    def _accept_connections(self):
        while self.server.hasPendingConnections():
            socket = self.server.nextPendingConnection()
            socket.setReadBufferSize(MAX_MESSAGE + 1)
            socket.readyRead.connect(lambda sock=socket: self._receive(sock))
            socket.disconnected.connect(socket.deleteLater)
            timeout = QTimer(socket)
            timeout.setSingleShot(True)
            timeout.timeout.connect(socket.abort)
            timeout.start(3500)
            self._receive(socket)

    def _receive(self, socket):
        if socket.bytesAvailable() > MAX_MESSAGE:
            socket.abort()
            return
        if not socket.canReadLine():
            return
        try:
            request = json.loads(bytes(socket.readLine()))
            key, uris = request["id"], request["uris"]
            if not secrets.compare_digest(request["credential"], self._credential):
                raise ValueError
            if not isinstance(key, str) or len(key) != 32 or not isinstance(uris, list) or len(uris) > 512:
                raise ValueError
            if not all(isinstance(uri, str) and not any(ch in uri for ch in "\x00\r\n") for uri in uris):
                raise ValueError
            if key not in self._seen:
                self._seen[key] = None
                if len(self._seen) > 2048:
                    del self._seen[next(iter(self._seen))]
                self.open_requested.emit(uris)
            socket.write(b"ok\n")
        except (ValueError, TypeError, KeyError):
            socket.write(b"error\n")
        socket.disconnectFromServer()

    def close(self):
        if self._primary:
            self.server.close()
            QLocalServer.removeServer(self.socket_name)
            try:
                self._credential_path.unlink(missing_ok=True)
            finally:
                self.lock.unlock()
                self._primary = False
