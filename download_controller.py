"""
download_controller.py — Smart Download Queue & Real-Time Stats
================================================================
Wraps aria2p to provide a high-level, type-safe API for adding downloads
(HTTP/HTTPS, magnet links, .torrent files) and streaming real-time
statistics.  Designed to be consumed by a Qt GUI or CLI.

Usage:
    from engine_manager import Aria2Engine
    from download_controller import DownloadController, DownloadType

    engine = Aria2Engine().start()
    ctrl   = DownloadController(engine)

    dl = ctrl.add("https://example.com/big.zip")
    for stats in ctrl.stream_stats(dl.gid):
        print(stats)             # DownloadStats dataclass
        if stats.is_complete:
            break
"""

from __future__ import annotations

import logging
import os
import re
import socket
import tempfile
import time
from dataclasses import dataclass, field
from enum import Enum, auto
from http.client import HTTPException
from pathlib import Path
from typing import Generator, Optional
from urllib.parse import unquote

import aria2p

from engine_manager import Aria2Engine
from hydownload.downloads.metadata import checked_bytes, magnet
from hydownload.guard import MAX_BYTES, allowed_ip, target, web_url
from hydownload.performance.cache import DownloadMetricsTracker
from hydownload.performance.policy import Balance, Parallelism
from hydownload.performance.relay import CredentialRelay

logger = logging.getLogger(__name__)


# ════════════════════════════════════════════════════════════════════════
#  Type Detection
# ════════════════════════════════════════════════════════════════════════

class DownloadType(Enum):
    HTTP     = auto()   # Direct HTTP/HTTPS link
    MAGNET   = auto()   # magnet:?xt=... URI
    TORRENT  = auto()   # Path to a local .torrent file

    @classmethod
    def detect(cls, source: str | Path) -> "DownloadType":
        """Auto-classify a download source string."""
        source = str(source).strip()

        if source.lower().startswith("magnet:?"):
            return cls.MAGNET

        if re.match(r"^https?://", source, re.IGNORECASE):
            return cls.HTTP
        if source.lower().endswith(".torrent") and os.path.isfile(os.path.expanduser(source)):
            return cls.TORRENT
        raise ValueError("Expected an HTTP(S) URL, magnet URI, or path to a .torrent file.")


METRICS_CACHE_FILE = Path.home() / ".aria2" / "hydownload_metrics.json"


# ════════════════════════════════════════════════════════════════════════
#  Real-Time Stats Dataclass
# ════════════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class DownloadStats:
    """Immutable snapshot of a download's current state."""

    gid: str
    name: str
    status: str                    # "active", "waiting", "paused", "error", "complete", "removed"
    total_bytes: int
    completed_bytes: int
    download_speed: int            # bytes/s
    upload_speed: int              # bytes/s
    progress: float                # 0.0 – 100.0
    eta_seconds: Optional[float]   # None if speed is 0 or unknown
    connections: int               # active HTTP connections
    num_seeders: int               # BitTorrent seeders
    num_peers: int                 # BitTorrent peers (leechers + seeders)
    files: list[str] = field(default_factory=list)
    error_message: str = ""
    is_metadata: bool = False
    followed_by: list[str] = field(default_factory=list)
    duration_seconds: float = 0.0  # Elapsed time actively downloading
    avg_speed: int = 0             # Average download speed in bytes/s
    max_speed: int = 0             # Maximum recorded download speed in bytes/s
    bitfield: str = ""             # Raw aria2 hex bitfield of piece completion

    is_torrent: bool = False
    seeding: bool = False
    file_names: list[str] = field(default_factory=list)
    selected_files: list[int] = field(default_factory=list)
    error_code: str = ""

    # ── Convenience properties ──────────────────────────────────────

    @property
    def is_complete(self) -> bool:
        # A full byte counter may precede checksum verification or a disk error.
        return not self.is_metadata and (
            self.status == "complete" or (self.status == "active" and self.seeding)
        )

    @property
    def is_error(self) -> bool:
        return self.status == "error"

    @property
    def is_active(self) -> bool:
        return self.status in ("active", "waiting", "fetching metadata") and not self.is_complete

    @property
    def download_speed_human(self) -> str:
        return self._humanize_speed(self.download_speed)

    @property
    def upload_speed_human(self) -> str:
        return self._humanize_speed(self.upload_speed)

    @property
    def total_human(self) -> str:
        return self._humanize_bytes(self.total_bytes)

    @property
    def completed_human(self) -> str:
        return self._humanize_bytes(self.completed_bytes)

    @property
    def eta_human(self) -> str:
        if self.eta_seconds is None:
            return "∞"
        s = int(self.eta_seconds)
        if s < 60:
            return f"{s}s"
        if s < 3600:
            return f"{s // 60}m {s % 60}s"
        h, rem = divmod(s, 3600)
        m = rem // 60
        return f"{h}h {m}m"

    @property
    def duration_human(self) -> str:
        s = int(self.duration_seconds)
        if s <= 0:
            return "—"
        if s < 60:
            return f"{s}s"
        if s < 3600:
            return f"{s // 60}m {s % 60:02d}s"
        h, rem = divmod(s, 3600)
        m = rem // 60
        sec = rem % 60
        return f"{h}h {m:02d}m {sec:02d}s"

    @property
    def avg_speed_human(self) -> str:
        if self.avg_speed <= 0:
            return "—"
        return self._humanize_speed(self.avg_speed)

    @property
    def max_speed_human(self) -> str:
        if self.max_speed <= 0:
            return "—"
        return self._humanize_speed(self.max_speed)

    @staticmethod
    def _humanize_speed(bps: float) -> str:
        for unit in ("B/s", "KB/s", "MB/s", "GB/s"):
            if bps < 1024:
                return f"{bps:.1f} {unit}"
            bps /= 1024
        return f"{bps:.1f} TB/s"

    @staticmethod
    def _humanize_bytes(b: float) -> str:
        for unit in ("B", "KB", "MB", "GB"):
            if b < 1024:
                return f"{b:.1f} {unit}"
            b /= 1024
        return f"{b:.1f} TB"


# ════════════════════════════════════════════════════════════════════════
#  Download Controller
# ════════════════════════════════════════════════════════════════════════

_ERRORS = {
    "2": "Connection timed out",
    "3": "File not found",
    "6": "Network error",
    "7": "Interrupted download",
    "8": "Server does not support resuming",
    "9": "Not enough disk space",
    "13": "File already exists",
    "19": "Could not resolve host",
    "22": "Unexpected HTTP response",
    "24": "Authentication failed",
    "32": "Checksum mismatch",
}


class DownloadController:
    """High-level manager for adding downloads and streaming live stats."""

    def __init__(self, engine: Aria2Engine) -> None:
        self.local = getattr(engine, "allow_loopback", False) is True
        self._engine = engine
        self._api: aria2p.API = engine.client
        self.metrics = DownloadMetricsTracker()
        self.balance = Balance()
        self.parallelism = Parallelism(min(getattr(engine, "connections", 16),
                                           getattr(engine, "splits", 16)))
        self._relay: CredentialRelay | None = None
        self._private_urls: dict[str, str] = {}
        self._applied_limit = 0
        self._pending_meta: dict[str, tuple] = {}
        self._metadata_results: dict[str, str] = {}
        self._seed = False
        self._seed_settings: dict[str, bool] = {}

    def configure(self, mode: str, endpoint: str = "", seed: bool = False) -> None:
        self.balance.configure(mode, endpoint)
        self._seed = bool(seed)

    def tick(self, stats: list[DownloadStats], global_stats: dict) -> None:
        """Apply feedback on the RPC worker. A failed adjustment must not lose a poll."""
        origin = self.parallelism.observe(stats, self.balance.mode)
        active = any(s.status == "active" and not s.seeding for s in stats)
        self.balance.sample(global_stats.get("download_speed", 0), active, origin)
        if self._applied_limit != self.balance.limit:
            try:
                self._api.client.change_global_option({
                    "max-overall-download-limit": str(self.balance.limit)
                })
                self._applied_limit = self.balance.limit
            except (OSError, HTTPException, ValueError, aria2p.ClientException):
                logger.warning("Bandwidth adjustment unavailable")
        for stat in stats:
            if stat.status == "active" and max(stat.completed_bytes, stat.total_bytes) > MAX_BYTES:
                self.cancel(stat.gid)
                continue
            if stat.status in ("complete", "removed", "error"):
                self._revoke(stat.gid)
            if not stat.is_torrent or stat.status in ("complete", "error", "removed"):
                self._seed_settings.pop(stat.gid, None)
                continue
            if self._seed_settings.get(stat.gid, False) != self._seed:
                try:
                    self._api.client.change_option(stat.gid, self._seed_options())
                    self._seed_settings[stat.gid] = self._seed
                except (OSError, HTTPException, ValueError, aria2p.ClientException):
                    logger.warning("Could not update seeding preference")
        global_stats.update(mode=self.balance.mode, latency_ms=self.balance.latency,
                            limit_bps=self._applied_limit, balance_status=self.balance.status)

    def _seed_options(self) -> dict:
        return {"seed-time": "720" if self._seed else "0", "seed-ratio": "1.0"}

    def _transport(self) -> CredentialRelay:
        if self._relay is None:
            self._relay = CredentialRelay(self.local)
        return self._relay

    def _revoke(self, gid: str):
        url = self._private_urls.pop(gid, None)
        if self._relay and url:
            self._relay.revoke(url)

    def close(self) -> None:
        if self._relay:
            self._relay.close()
            self._relay = None
            self._private_urls.clear()
        for stage, *_ in self._pending_meta.values():
            stage.cleanup()
        self._pending_meta.clear()
        self.metrics.close()
        self.parallelism.cache.save(force=True)

    # ── Add Downloads ───────────────────────────────────────────────

    def add(
        self,
        source: str | Path,
        download_dir: Optional[str | Path] = None,
        options: Optional[dict] = None,
    ) -> aria2p.Download:
        """
        Auto-detect the source type and add it to the aria2 queue.

        Returns the aria2p.Download handle for tracking.
        """
        source = str(source).strip()
        dtype = DownloadType.detect(source)
        opts = dict(options or {})
        resume = opts.pop("_resume", False)
        browser = opts.pop("_browser", False)
        if opts.keys() - {"gid", "out", "header", "referer", "select-file", "auto-file-renaming",
                          "split", "max-connection-per-server", "min-split-size", "pause", "continue",
                          "max-tries", "retry-wait", "timeout", "max-file-not-found"}:
            raise ValueError("Unsupported download options")
        opts.pop("continue", None)

        root = Path(download_dir or getattr(self._engine, "download_dir", None) or Path.cwd()).expanduser().resolve()
        opts["dir"] = str(root)

        opts.update(self._seed_options())
        transfer = None
        relay_url = None

        if dtype == DownloadType.HTTP:
            parsed = web_url(source, self.local)
            leaf = unquote(parsed.path.rsplit("/", 1)[-1])
            transfer = self.parallelism.prepare(source, opts, self.balance.mode)
            guarded = (browser or opts.get("header") or opts.get("referer") or parsed.query
                       or parsed.fragment or ";" in parsed.path or not Path(leaf).suffix
                       or leaf.lower().endswith((".torrent", ".metalink", ".meta4")))
            if guarded:
                relay_url = self._transport().register(source, opts)
            else:
                # Keep bulk transfers native. aria2 owns any subsequent redirects.
                answers = socket.getaddrinfo(*transfer.target, type=socket.SOCK_STREAM)
                if not answers or not all(allowed_ip(str(a[4][0]), self.local) for a in answers):
                    raise ValueError("Non-public address")
                opts["out"] = target(root, opts.get("out") or leaf,
                                     resume=opts.get("auto-file-renaming") == "false").name
            try:
                downloads = self._api.add_uris([relay_url or source], options=opts)
            except Exception:
                if relay_url and self._relay:
                    self._relay.revoke(relay_url)
                raise

        elif dtype == DownloadType.MAGNET:
            uri, digest, trackers = magnet(source, self._transport())
            root.mkdir(parents=True, exist_ok=True)
            stage = tempfile.TemporaryDirectory(prefix=".hy-meta-", dir=root)
            meta = dict(opts, dir=stage.name)
            meta.update({"bt-metadata-only": "true", "bt-save-metadata": "true"})
            try:
                downloads = self._api.add_magnet(uri, options=meta)
            except Exception:
                stage.cleanup()
                raise
            item = downloads[0] if isinstance(downloads, list) else downloads
            self._pending_meta[item.gid] = (stage, root, digest, trackers, opts, resume)

        elif dtype == DownloadType.TORRENT:
            data = checked_bytes(Path(source).expanduser(), root, self._transport(), resume=resume)
            gid = self._api.client.add_torrent(data, [], opts)
            downloads = self._api.get_download(gid)

        else:
            raise ValueError(f"Unsupported download type: {dtype}")

        # aria2p returns a list; we want the first (and usually only) item
        dl = downloads[0] if isinstance(downloads, list) else downloads
        if relay_url:
            self._private_urls[dl.gid] = relay_url
        if transfer is not None:
            self.parallelism.transfers[dl.gid] = transfer
        else:
            self._seed_settings[dl.gid] = self._seed
        logger.info("Queued %s download", dtype.name)
        return dl

    def add_batch(
        self,
        sources: list[str],
        download_dir: Optional[str | Path] = None,
    ) -> list[aria2p.Download]:
        """Add multiple sources in one call."""
        return [self.add(s, download_dir=download_dir) for s in sources]

    # ── Live Stats ──────────────────────────────────────────────────

    def get_stats(self, gid: str) -> DownloadStats:
        """Get a one-shot stats snapshot for a given GID."""
        dl = self._api.get_download(gid)
        return self._make_stats(dl)

    def stream_stats(
        self,
        gid: str,
        interval: float = 0.5,
    ) -> Generator[DownloadStats, None, None]:
        """
        Yield DownloadStats every *interval* seconds until the download
        finishes, errors out, or is removed.

        Designed to be consumed in a worker thread feeding a Qt signal.
        """
        while True:
            try:
                dl = self._api.get_download(gid)
            except aria2p.ClientException:
                logger.warning("Lost RPC connection while streaming GID=%s", gid)
                return

            stats = self._make_stats(dl)
            yield stats

            if stats.status in ("complete", "error", "removed"):
                return

            time.sleep(interval)

    def get_all_stats(self) -> list[DownloadStats]:
        """Snapshot of every download in the queue."""
        downloads = self._api.get_downloads()
        return [self._make_stats(dl) for dl in downloads]

    def get_global_stats(self) -> dict:
        """Global speed / queue counts from aria2."""
        st = self._api.get_stats()
        return {
            "download_speed": st.download_speed,
            "upload_speed": st.upload_speed,
            "num_active": st.num_active,
            "num_waiting": st.num_waiting,
            "num_stopped": st.num_stopped,
        }

    # ── Queue Control ───────────────────────────────────────────────

    def pause(self, gid: str) -> bool:
        dl = self._api.get_download(gid)
        return dl.pause()

    def resume(self, gid: str) -> bool:
        dl = self._api.get_download(gid)
        return dl.resume()

    def cancel(self, gid: str) -> bool:
        dl = self._api.get_download(gid)
        # Download.remove() defaults to deleting the control file, even with files=False.
        result = self._api.remove([dl], force=True, files=False, clean=False)[0]
        if isinstance(result, Exception):
            raise result
        self._revoke(gid)
        pending = self._pending_meta.pop(gid, None)
        if pending:
            pending[0].cleanup()
        self.metrics.discard(gid)
        self.parallelism.transfers.pop(gid, None)
        self._seed_settings.pop(gid, None)
        return bool(result)

    def select_files(self, gid: str, indices: list[int]) -> bool:
        dl = self._api.get_download(gid)
        if not dl.is_torrent or any(f.is_metadata for f in dl.files) or not indices or any(
            type(i) is not int or i < 1 or i > len(dl.files) for i in indices
        ):
            raise ValueError("Select at least one valid torrent file")
        selection = ",".join(str(i) for i in sorted(set(indices)))
        return self._api.client.change_option(gid, {"select-file": selection}) == "OK"

    def pause_all(self) -> None:
        self._api.pause_all()

    def resume_all(self) -> None:
        self._api.resume_all()

    def purge_completed(self) -> None:
        """Remove finished/errored downloads from the results list."""
        self._api.purge()

    # ── Private ─────────────────────────────────────────────────────

    def _make_stats(self, dl: aria2p.Download) -> DownloadStats:
        """Convert an aria2p.Download into our immutable stats object."""
        total = dl.total_length
        done = dl.completed_length
        speed = dl.download_speed
        progress = min(100.0, done / total * 100) if total > 0 else 0.0
        eta = max(0, total - done) / speed if speed > 0 and total else None

        is_torrent = bool(getattr(dl, "is_torrent", False) or getattr(dl, "info_hash", None)
                          or getattr(dl, "bittorrent", None))
        entries = getattr(dl, "files", []) or []
        files, names, selected = [], [], []
        for index, entry in enumerate(entries, 1):
            path = getattr(entry, "path", None)
            if not path or str(path) == ".":
                continue
            files.append(str(path))
            try:
                names.append(str(Path(path).relative_to(dl.dir)))
            except (AttributeError, TypeError, ValueError):
                names.append(Path(path).name)
            if getattr(entry, "selected", True):
                selected.append(index)

        try:
            raw_name = str(dl.name or "(unknown)")
        except (AttributeError, IndexError, KeyError):
            raw_name = names[0] if names else "(unknown)"
        followed = getattr(dl, "followed_by_ids", None)
        if followed is None:
            followed = [str(getattr(f, "gid", f)) for f in getattr(dl, "followed_by", [])]
        if dl.gid in self._pending_meta and dl.status in ("complete", "removed", "error"):
            stage, root, digest, trackers, options, resume = self._pending_meta.pop(dl.gid)
            try:
                if dl.status == "complete":
                    path = next(Path(stage.name).glob("*.torrent"))
                    data = checked_bytes(path, root, self._relay, digest, trackers, resume)
                    options.pop("gid", None)
                    options.update(self._seed_options())
                    self._metadata_results[dl.gid] = self._api.client.add_torrent(data, [], options)
            except (OSError, ValueError, StopIteration, aria2p.ClientException, HTTPException):
                self._metadata_results[dl.gid] = ""
            finally:
                stage.cleanup()
        if dl.gid in self._metadata_results:
            child = self._metadata_results[dl.gid]
            followed = [child] if child else []
        is_meta = bool(dl.gid in self._pending_meta or dl.gid in self._metadata_results or followed or (is_torrent and raw_name.startswith("[METADATA]")))
        clean_name = raw_name.removeprefix("[METADATA]").strip() if is_meta else raw_name
        if not files and not is_torrent:
            # aria2p may fall back to the request URI before a filename is resolved.
            clean_name = clean_name.split("?", 1)[0].split("#", 1)[0]
        if is_meta:
            files, names, selected = [], [], []
        status = dl.status
        if self._metadata_results.get(dl.gid) == "":
            status = "error"
        if status == "complete" and not is_meta:
            progress = 100.0
        if is_meta and status in ("active", "waiting"):
            status = "fetching metadata"
        seeding = (is_torrent and not is_meta and status == "active"
                   and getattr(dl, "seeder", False) is True)
        num_peers = dl.connections if is_torrent else 0
        try:
            num_seeders = (getattr(dl, "num_seeders", 0) or 0) if is_torrent else 0
        except KeyError:
            num_seeders = 0
        error_code = str(getattr(dl, "error_code", "") or "") if status == "error" else ""
        error_msg = ""
        if status == "error":
            # Daemon text may echo a signed URL or an authentication header.
            error_msg = _ERRORS.get(error_code, "Download failed")
            if error_code.isdigit():
                error_msg += f" (aria2 {error_code})"

        duration, avg_speed, max_speed = self.metrics.update(
            metric_key=dl.gid, speed=speed, done=done, total=total, is_meta=is_meta,
            is_complete=status == "complete" or seeding, active=status == "active",
        )

        return DownloadStats(
            gid=dl.gid,
            name=clean_name,
            status=status,
            total_bytes=total,
            completed_bytes=done,
            download_speed=speed,
            upload_speed=dl.upload_speed,
            progress=round(progress, 2),
            eta_seconds=eta,
            connections=dl.connections,
            num_seeders=num_seeders,
            num_peers=num_peers,
            files=files,
            error_message=error_msg,
            error_code=error_code,
            is_torrent=is_torrent,
            seeding=seeding,
            file_names=names,
            selected_files=selected,
            is_metadata=is_meta,
            followed_by=followed,
            duration_seconds=duration,
            avg_speed=avg_speed,
            max_speed=max_speed,
            bitfield=getattr(dl, "bitfield", "") or "",
        )


# ── Quick self-test ─────────────────────────────────────────────────────
if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG, format="%(levelname)s  %(message)s")

    from engine_manager import Aria2Engine

    with Aria2Engine(download_dir="~/Downloads/hydownload managers") as engine:
        ctrl = DownloadController(engine)

        # Small test file
        TEST_URL = "https://speed.hetzner.de/100MB.bin"
        dl = ctrl.add(TEST_URL)

        print(f"\n{'─' * 60}")
        print(f"  Downloading: {dl.name}")
        print(f"  GID:         {dl.gid}")
        print(f"{'─' * 60}\n")

        for stats in ctrl.stream_stats(dl.gid, interval=1.0):
            bar_len = 30
            filled  = int(bar_len * stats.progress / 100)
            bar     = "█" * filled + "░" * (bar_len - filled)
            print(
                f"\r  [{bar}] {stats.progress:5.1f}%  "
                f"{stats.download_speed_human:>12}  "
                f"ETA {stats.eta_human:>8}  "
                f"Conn {stats.connections}",
                end="", flush=True,
            )
            if stats.is_complete:
                print("\n\n  ✓ Download complete!")
                break
            if stats.is_error:
                print(f"\n\n  ✗ Error: {stats.error_message}")
                break

    print("  ✓ Engine stopped cleanly.")
