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

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from typing import Generator, Optional

import aria2p

from engine_manager import Aria2Engine

logger = logging.getLogger(__name__)


# ════════════════════════════════════════════════════════════════════════
#  Type Detection
# ════════════════════════════════════════════════════════════════════════

class DownloadType(Enum):
    HTTP     = auto()   # Direct HTTP/HTTPS link
    MAGNET   = auto()   # magnet:?xt=... URI
    TORRENT  = auto()   # Path to a local .torrent file

    @classmethod
    def detect(cls, source: str) -> "DownloadType":
        """Auto-classify a download source string."""
        source = source.strip()

        if source.lower().startswith("magnet:"):
            return cls.MAGNET

        if source.lower().endswith(".torrent") and (
            os.path.isfile(source) or os.path.isfile(os.path.expanduser(source))
        ):
            return cls.TORRENT

        # Broad HTTP/HTTPS pattern (also catches FTP, SFTP)
        if re.match(r"^https?://", source, re.IGNORECASE):
            return cls.HTTP

        # Last-resort: check if it's a file
        expanded = os.path.expanduser(source)
        if os.path.isfile(expanded) and expanded.lower().endswith(".torrent"):
            return cls.TORRENT

        raise ValueError(
            f"Cannot determine download type for: {source!r}\n"
            "Expected an HTTP(S) URL, magnet: URI, or path to a .torrent file."
        )


# ════════════════════════════════════════════════════════════════════════
#  Download Metrics Tracker (Duration, Avg Speed, Peak Speed)
# ════════════════════════════════════════════════════════════════════════

METRICS_CACHE_FILE = Path.home() / ".aria2" / "hydownload_metrics.json"


class DownloadMetricsTracker:
    """Tracks start time, duration, peak speed, and average speed per GID, persisting across sessions."""

    _MAX_ENTRIES = 200
    _MAX_AGE_SECONDS = 30 * 24 * 3600

    def __init__(self, cache_file: Path = METRICS_CACHE_FILE):
        self.cache_file = cache_file
        self._metrics: dict[str, dict] = {}
        self._load()

    def _prune(self):
        now = time.time()
        valid = {
            k: v for k, v in self._metrics.items()
            if isinstance(v, dict) and (now - v.get("updated_at", now)) <= self._MAX_AGE_SECONDS
        }
        if len(valid) > self._MAX_ENTRIES:
            sorted_items = sorted(valid.items(), key=lambda kv: kv[1].get("updated_at", 0.0), reverse=True)
            valid = dict(sorted_items[:self._MAX_ENTRIES])
        self._metrics = valid

    def _load(self):
        try:
            if self.cache_file.exists():
                with open(self.cache_file, "r", encoding="utf-8") as f:
                    self._metrics = json.load(f)
                self._prune()
        except Exception as e:
            logger.warning("Could not load download metrics cache: %s", e)

    def _save(self):
        try:
            self._prune()
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            with open(self.cache_file, "w", encoding="utf-8") as f:
                json.dump(self._metrics, f, indent=2)
        except Exception as e:
            logger.warning("Could not save download metrics cache: %s", e)

    def update(
        self,
        metric_key: str,
        speed: int,
        done: int,
        total: int,
        is_meta: bool,
        is_complete: bool,
    ) -> tuple[float, int, int]:
        """
        Record real-time progress sample and return (duration_seconds, avg_speed, max_speed).
        """
        if is_meta or not metric_key:
            return 0.0, 0, 0

        now = time.time()
        record = self._metrics.get(metric_key)

        if not record:
            record = {
                "start_time": now if (speed > 0 or done > 0) else 0.0,
                "finish_time": None,
                "updated_at": now,
                "max_speed": speed,
                "total_bytes": total,
                "completed_bytes": done,
            }
            self._metrics[metric_key] = record
        else:
            if record.get("start_time", 0.0) <= 0.0 and (speed > 0 or done > 0):
                record["start_time"] = now

            if speed > record.get("max_speed", 0):
                record["max_speed"] = speed

            record["updated_at"] = now
            record["total_bytes"] = total
            record["completed_bytes"] = done

        start = record.get("start_time", 0.0)
        if start <= 0.0:
            start = now

        # Handle completion
        if is_complete and record.get("finish_time") is None:
            record["finish_time"] = now
            self._save()

        finish = record.get("finish_time")
        duration = max(0.0, (finish - start) if finish else (now - start))

        # Calculate average download speed across duration
        if duration > 0 and done > 0:
            avg_speed = int(done / duration)
        else:
            avg_speed = 0

        max_speed = record.get("max_speed", 0)
        return duration, avg_speed, max_speed

    def get_metrics(self, gid: str) -> tuple[float, int, int]:
        record = self._metrics.get(gid)
        if not record:
            return 0.0, 0, 0
        start = record.get("start_time", 0.0)
        finish = record.get("finish_time")
        duration = max(0.0, (finish - start) if finish else (time.time() - start if start > 0 else 0.0))
        done = record.get("completed_bytes", 0)
        avg = int(done / duration) if duration > 0 and done > 0 else 0
        return duration, avg, record.get("max_speed", 0)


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

    # ── Convenience properties ──────────────────────────────────────

    @property
    def is_complete(self) -> bool:
        return self.status == "complete" or (
            self.total_bytes > 0
            and self.completed_bytes >= self.total_bytes
            and not self.is_metadata
        )

    @property
    def is_error(self) -> bool:
        return self.status == "error"

    @property
    def is_active(self) -> bool:
        return self.status in ("active", "waiting") and not self.is_complete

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
    def _humanize_speed(bps: int) -> str:
        for unit in ("B/s", "KB/s", "MB/s", "GB/s"):
            if bps < 1024:
                return f"{bps:.1f} {unit}"
            bps /= 1024
        return f"{bps:.1f} TB/s"

    @staticmethod
    def _humanize_bytes(b: int) -> str:
        for unit in ("B", "KB", "MB", "GB"):
            if b < 1024:
                return f"{b:.1f} {unit}"
            b /= 1024
        return f"{b:.1f} TB"


# ════════════════════════════════════════════════════════════════════════
#  Download Controller
# ════════════════════════════════════════════════════════════════════════

class DownloadController:
    """High-level manager for adding downloads and streaming live stats."""

    def __init__(self, engine: Aria2Engine) -> None:
        self._engine = engine
        self._api: aria2p.API = engine.client
        self.metrics = DownloadMetricsTracker()

    # ── Add Downloads ───────────────────────────────────────────────

    def add(
        self,
        source: str,
        download_dir: Optional[str | Path] = None,
        options: Optional[dict] = None,
    ) -> aria2p.Download:
        """
        Auto-detect the source type and add it to the aria2 queue.

        Returns the aria2p.Download handle for tracking.
        """
        dtype = DownloadType.detect(source)
        opts = dict(options or {})

        if download_dir:
            opts["dir"] = str(Path(download_dir).expanduser().resolve())

        logger.info("Adding %s download: %s", dtype.name, source[:120])

        if dtype == DownloadType.HTTP:
            downloads = self._api.add(source, options=opts)

        elif dtype == DownloadType.MAGNET:
            downloads = self._api.add_magnet(source, options=opts)

        elif dtype == DownloadType.TORRENT:
            torrent_path = Path(source).expanduser().resolve()
            if not torrent_path.is_file():
                raise FileNotFoundError(f"Torrent file not found: {torrent_path}")
            downloads = self._api.add_torrent(str(torrent_path), options=opts)

        else:
            raise ValueError(f"Unsupported download type: {dtype}")

        # aria2p returns a list; we want the first (and usually only) item
        dl = downloads[0] if isinstance(downloads, list) else downloads
        logger.info("Queued GID=%s  name=%s", dl.gid, dl.name)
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
                dl.update()   # refresh from RPC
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
        try:
            files = [f.path for f in dl.files if f.path]
        except Exception:
            files = []
        res = dl.remove(force=True)
        self._cleanup_aria2_control_files(files)
        return res

    @staticmethod
    def _cleanup_aria2_control_files(files: list[str]) -> None:
        """Remove leftover .aria2 control files after completion or cancellation."""
        for fpath in files:
            try:
                p = Path(fpath)
                for candidate in (Path(f"{p}.aria2"), Path(f"{p.parent}.aria2")):
                    if candidate.is_file():
                        candidate.unlink()
            except Exception:
                pass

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
        done  = dl.completed_length
        speed = dl.download_speed

        # Progress
        progress = (done / total * 100.0) if total > 0 else 0.0

        # ETA
        remaining = total - done
        eta = (remaining / speed) if speed > 0 else None

        # BitTorrent peer info
        num_seeders = 0
        num_peers   = 0
        is_seeder   = False
        try:
            if dl.bittorrent:
                num_seeders = getattr(dl, "num_seeders", 0) or 0
                # Connections for BT means peers
                num_peers = dl.connections or 0
                is_seeder = getattr(dl, "seeder", False) is True
        except Exception:
            pass

        # File list
        try:
            files = [f.path for f in dl.files if f.path]
        except Exception:
            files = []

        # Error message
        error_msg = ""
        if dl.status == "error":
            error_msg = getattr(dl, "error_message", "") or str(
                getattr(dl, "error_code", "")
            )

        raw_name = dl.name or "(unknown)"
        is_meta = raw_name.startswith("[METADATA]")
        clean_name = raw_name.replace("[METADATA]", "").strip() if is_meta else raw_name

        status = dl.status
        if is_meta and status in ("active", "waiting"):
            status = "fetching metadata"
        elif not is_meta and ((total > 0 and done >= total) or is_seeder):
            # 100% finished — mark as complete
            status = "complete"
            if is_seeder and dl.status == "active":
                try:
                    dl.pause()
                except Exception:
                    pass
            # Clean up any leftover .aria2 control file left by pausing a seeder
            self._cleanup_aria2_control_files(files)

        followed = []
        raw_followed = getattr(dl, "followed_by", []) or []
        for f in raw_followed:
            if hasattr(f, "gid"):
                followed.append(str(f.gid))
            elif isinstance(f, str):
                followed.append(f)

        is_complete = (status == "complete") or (not is_meta and total > 0 and done >= total)
        info_hash = getattr(dl, "info_hash", "") or ""
        stable_key = info_hash or (files[0] if files else clean_name) or dl.gid

        duration, avg_speed, max_speed = self.metrics.update(
            metric_key=stable_key,
            speed=speed,
            done=done,
            total=total,
            is_meta=is_meta,
            is_complete=is_complete,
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
