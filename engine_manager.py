"""
engine_manager.py — aria2c RPC Daemon Lifecycle Manager
========================================================
Launches aria2c as a hidden subprocess in RPC mode on a dynamically-assigned
free port, with optimised settings for multi-connection HTTP downloads and
BitTorrent/DHT support. Handles shutdown via atexit and the context manager.

Usage:
    engine = Aria2Engine(download_dir="~/Downloads")
    engine.start()          # aria2c is now listening on engine.rpc_port
    ...
    engine.stop()           # or let atexit / 'with' handle it
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import platform
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import Optional

import aria2p

logger = logging.getLogger(__name__)


class _LocalClient(aria2p.Client):
    """Keep authenticated RPC on loopback, independent of proxies and netrc."""

    def post(self, payload: str) -> dict:
        connection = HTTPConnection("127.0.0.1", self.port, timeout=self.timeout)
        try:
            connection.request("POST", "/jsonrpc", payload.encode("utf-8"),
                               {"Content-Type": "application/json"})
            return json.loads(connection.getresponse().read())
        finally:
            connection.close()


class Aria2EngineError(Exception):
    """Raised when the aria2c daemon cannot start or is misconfigured."""


class Aria2Engine:
    """Manages the full lifecycle of an aria2c RPC daemon subprocess."""

    # ── Defaults ────────────────────────────────────────────────────────
    _DEFAULT_CONNECTIONS = 16        # -x (max-connection-per-server)
    _DEFAULT_SPLITS      = 16       # -s (split / concurrent chunks)
    _STARTUP_TIMEOUT_SEC = 8.0
    _STARTUP_POLL_SEC    = 0.25

    @staticmethod
    def _find_aria2c(explicit_path: Optional[str] = None) -> Optional[str]:
        if explicit_path and os.path.isfile(explicit_path):
            return explicit_path

        is_win = sys.platform == "win32"
        bin_name = "aria2c.exe" if is_win else "aria2c"

        # 1. Check PyInstaller _MEIPASS bundle (works on both macOS and Windows)
        if hasattr(sys, "_MEIPASS"):
            bundle_p = Path(sys._MEIPASS) / "bin" / bin_name
            if bundle_p.is_file():
                return str(bundle_p)

        exe_dir = Path(sys.executable).parent

        if is_win:
            # 2. Windows: check next to the .exe (dev mode staging)
            dev_p = exe_dir / "bin" / bin_name
            if dev_p.is_file():
                return str(dev_p)

            # 3. Windows: common install locations
            win_candidates = [
                Path(os.environ.get("LOCALAPPDATA", "")) / "aria2" / "aria2c.exe",
                Path("C:/ProgramData/chocolatey/bin/aria2c.exe"),
                Path("C:/Program Files/aria2/aria2c.exe"),
                Path("C:/Program Files (x86)/aria2/aria2c.exe"),
            ]
            for p in win_candidates:
                if p.is_file():
                    return str(p)
        else:
            # 2. macOS .app bundle paths (Contents/Resources/bin, Contents/Frameworks/bin)
            contents_dir = exe_dir.parent
            for sub in ("Resources/bin/aria2c", "Frameworks/bin/aria2c", "MacOS/bin/aria2c"):
                app_p = contents_dir / sub
                if app_p.is_file():
                    return str(app_p)

            # 3. macOS: PATH and standard Homebrew locations
            for cand in ("aria2c", "/opt/homebrew/bin/aria2c", "/usr/local/bin/aria2c"):
                found = shutil.which(cand) or (cand if os.path.isfile(cand) else None)
                if found:
                    return found

        # 4. Generic PATH search (last resort, any OS)
        found = shutil.which(bin_name)
        if found:
            return found
        return None

    def __init__(
        self,
        download_dir: str | Path = "~/Downloads",
        connections: int = _DEFAULT_CONNECTIONS,
        splits: int = _DEFAULT_SPLITS,
        rpc_secret: Optional[str] = None,
        aria2c_path: Optional[str] = None,
        extra_args: Optional[list[str]] = None,
        session_file: Optional[str | Path] = None,
        allow_loopback: bool = False,
    ) -> None:
        self.allow_loopback = allow_loopback
        self.download_dir = Path(download_dir).expanduser().resolve()
        self.connections = connections
        self.splits = splits
        # Always authenticate aria2 RPC with a fresh per-launch secret unless explicitly provided
        self._explicit_secret = rpc_secret
        self.rpc_secret = rpc_secret or secrets.token_urlsafe(32)
        self.extra_args = extra_args or []
        self.session_file = (
            Path(session_file).expanduser().resolve()
            if session_file is not None
            else None
        )

        # Locate the aria2c binary
        self._aria2c_bin = self._find_aria2c(aria2c_path)
        if not self._aria2c_bin:
            install_hint = (
                "choco install aria2  (or download from https://github.com/aria2/aria2/releases)"
                if sys.platform == "win32"
                else "brew install aria2"
            )
            raise Aria2EngineError(
                f"aria2c not found on PATH or app bundle. Install it with: {install_hint}"
            )

        # Runtime state (populated after .start())
        self._process: Optional[subprocess.Popen] = None
        self._rpc_port: Optional[int] = None
        self._client: Optional[aria2p.API] = None
        self._stopped = False

    # ── Properties ──────────────────────────────────────────────────────

    @property
    def rpc_port(self) -> int:
        """The local TCP port aria2c is listening on."""
        if self._rpc_port is None:
            raise Aria2EngineError("Engine not started yet — call .start() first")
        return self._rpc_port

    @property
    def rpc_url(self) -> str:
        return f"http://127.0.0.1:{self.rpc_port}/jsonrpc"

    @property
    def client(self) -> aria2p.API:
        """Return a connected aria2p.API client, creating one if needed."""
        if self._client is None:
            self._client = aria2p.API(
                _LocalClient(
                    host="http://127.0.0.1",
                    port=self.rpc_port,
                    secret=self.rpc_secret,
                    timeout=2.0,
                )
            )
        return self._client

    @property
    def is_running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    # ── Public API ──────────────────────────────────────────────────────

    def _launch_and_wait(self) -> tuple[bool, str]:
        """Build command, launch aria2c subprocess, and wait for RPC readiness."""
        cmd = self._build_command()
        logger.info("Starting aria2c on loopback")

        popen_kwargs: dict = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "stdin": subprocess.DEVNULL,
        }
        if platform.system() == "Windows":
            # Suppress the black console window that would flash on screen
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            # Prevent the child from receiving Ctrl-C meant for the parent
            popen_kwargs["start_new_session"] = True

        # A private one-use config keeps the RPC credential out of process listings.
        if any(c in self.rpc_secret for c in "\r\n\x00"):
            raise ValueError("Invalid RPC secret")
        with tempfile.TemporaryDirectory(prefix="hy-rpc-") as private:
            config = Path(private) / "aria2.conf"
            config.touch(mode=0o600)
            config.write_text(f"rpc-secret={self.rpc_secret}\n", encoding="utf8")
            cmd[cmd.index("--no-conf=true")] = f"--conf-path={config}"
            popen_kwargs["env"] = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
            self._process = subprocess.Popen(cmd, **popen_kwargs)
            if self._wait_for_rpc():
                return True, ""

        # Never read a live pipe or surface daemon output (may contain credentials).
        exit_code = self._process.poll()
        self._kill_process()
        return False, "RPC timed out" if exit_code is None else f"exit code {exit_code}"

    def start(self) -> "Aria2Engine":
        """Launch the aria2c daemon and block until the RPC port is ready."""
        if self.is_running:
            logger.info("aria2c is already running on port %d", self.rpc_port)
            return self

        self._stopped = False
        self._client = None
        self.rpc_secret = self._explicit_secret or secrets.token_urlsafe(32)
        self._rpc_port = self._find_free_port()
        self.download_dir.mkdir(parents=True, exist_ok=True)
        if self.session_file is not None:
            self.session_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.session_file.is_file():
                self.session_file.chmod(0o600)

        ok, failure = self._launch_and_wait()
        if not ok and self.session_file is not None and self.session_file.is_file():
            logger.warning(
                "aria2c failed to start with session file %s; backing up and retrying clean launch.",
                self.session_file,
            )
            try:
                self.session_file.replace(self.session_file.with_suffix(".session.bak"))
            except OSError as e:
                logger.warning("Could not back up corrupted session file %s: %s", self.session_file, e)
            ok, failure = self._launch_and_wait()

        if not ok:
            raise Aria2EngineError(
                f"aria2c failed to start within {self._STARTUP_TIMEOUT_SEC}s.\n"
                f"{failure}"
            )

        # Register atexit fallback (let Qt handle normal termination via closeEvent)
        atexit.register(self.stop)

        logger.info("aria2c ready on port %d", self._rpc_port)
        return self

    def stop(self) -> None:
        """Gracefully shut down the aria2c daemon."""
        if self._stopped:
            return
        self._stopped = True
        atexit.unregister(self.stop)

        try:
            if self._process is None or not self.is_running:
                logger.debug("aria2c process is not running; nothing to stop.")
                return

            logger.info("Shutting down aria2c (pid=%d) …", self._process.pid)

            # On POSIX aria2 handles SIGTERM gracefully without the RPC delay.
            # On Windows terminate() is abrupt, so give RPC time to flush first.
            if sys.platform == "win32":
                try:
                    self.client.client.shutdown()
                    self._process.wait(timeout=4)
                    return
                except (OSError, HTTPException, ValueError, aria2p.ClientException,
                        subprocess.TimeoutExpired):
                    pass

            try:
                self._process.terminate()
                self._process.wait(timeout=2)
                logger.info("aria2c terminated via SIGTERM.")
                return
            except subprocess.TimeoutExpired:
                pass

            self._kill_process()
            logger.warning("aria2c killed via SIGKILL.")
        except Exception as e:
            logger.debug("Engine stop exception: %s", e)

    def restart(self) -> "Aria2Engine":
        """Stop and re-start the daemon (port may change)."""
        self.stop()
        self._stopped = False
        self._client = None
        return self.start()

    # ── Context-manager protocol ────────────────────────────────────────

    def __enter__(self) -> "Aria2Engine":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    # ── Internal helpers ────────────────────────────────────────────────

    def _build_command(self) -> list[str]:
        """Assemble the aria2c CLI arguments."""
        assert self._aria2c_bin
        cmd = [
            self._aria2c_bin,
            "--no-conf=true",
            f"--stop-with-process={os.getpid()}",
            "--no-netrc=true",
            "--enable-rpc=true",
            "--rpc-save-upload-metadata=false",
            "--rpc-max-request-size=12M",
            f"--rpc-listen-port={self._rpc_port}",
            "--rpc-listen-all=false",          # localhost only
            f"--dir={self.download_dir}",
            f"--max-connection-per-server={self.connections}",
            f"--split={self.splits}",
            "--min-split-size=1M",
            "--continue=false",
            "--rpc-allow-origin-all=false",
            "--check-certificate=true",
            "--timeout=20",
            "--bt-force-encryption=false",  # allow peers that do not negotiate encryption
            "--bt-min-crypto-level=arc4",
            "--bt-require-crypto=false",
            "--follow-metalink=false",
            "--max-concurrent-downloads=5",
            "--optimize-concurrent-downloads=true",
            "--max-overall-download-limit=0",  # unlimited
            "--max-overall-upload-limit=1M",   # prevent upload saturation from choking download ACKs
            "--disk-cache=64M",                # larger write buffer reduces disk I/O bottlenecks
            "--file-allocation=none",          # instant start without disk pre-allocation pause
            "--connect-timeout=10",

            # ── BitTorrent / DHT ────────────────────────────────────────
            "--enable-dht=true",
            "--enable-dht6=true",
            "--enable-peer-exchange=true",
            "--listen-port=6881-6999",
            "--dht-listen-port=6881-6999",
            "--bt-tracker-connect-timeout=5",  # don't stall 60s on dead trackers after metadata
            "--bt-tracker-timeout=5",
            "--bt-enable-lpd=false",
            "--bt-max-peers=150",
            "--bt-request-peer-speed-limit=200K",
            "--bt-prioritize-piece=head",
            "--seed-ratio=1.0",
            "--bt-save-metadata=false",
            "--follow-torrent=false",

            # ── Misc ────────────────────────────────────────────────────
            "--auto-file-renaming=true",
            "--allow-overwrite=false",
            "--check-integrity=true",
            "--console-log-level=warn",
            "--summary-interval=0",
            "--daemon=false",                  # stay in foreground for Popen
        ]

        if self.session_file is None:
            cmd.append("--seed-time=0")
        else:
            # Legacy session support is opt-in. Session files may hold private URLs.
            cmd.extend([f"--save-session={self.session_file}", "--save-session-interval=10"])
            if self.session_file.is_file():
                cmd.append(f"--input-file={self.session_file}")


        cmd.extend(arg for arg in self.extra_args if not arg.startswith(("--no-conf", "--conf-path", "--rpc-", "--enable-rpc")))
        return cmd

    @staticmethod
    def _find_free_port() -> int:
        """Ask the OS for an unused ephemeral TCP port."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def _wait_for_rpc(self) -> bool:
        """Poll the RPC port until it responds or we time out."""
        deadline = time.monotonic() + self._STARTUP_TIMEOUT_SEC
        while time.monotonic() < deadline:
            # Check if the process died
            if self._process is None or self._process.poll() is not None:
                return False
            try:
                _LocalClient(port=self.rpc_port, secret=self.rpc_secret, timeout=0.5).get_version()
                return True
            except (OSError, HTTPException, ValueError, aria2p.ClientException):
                time.sleep(self._STARTUP_POLL_SEC)
        return False

    def _kill_process(self) -> None:
        """Force-kill the subprocess."""
        if self._process and self._process.poll() is None:
            self._process.kill()
            self._process.wait(timeout=2)

# ── Quick self-test ─────────────────────────────────────────────────────
if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG, format="%(levelname)s  %(message)s")

    with Aria2Engine(download_dir="~/Downloads/hydownload managers") as engine:
        print(f"✓ aria2c running on port {engine.rpc_port}")
        version = engine.client.client.get_version()
        print(f"  Version : {version}")
        stats = engine.client.get_stats()
        print(f"  Speed   : ↓ {stats.download_speed_string()}")
        input("  Press Enter to shut down …")

    print("✓ aria2c stopped cleanly.")
