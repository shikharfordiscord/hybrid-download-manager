"""Small, private numeric caches. No addresses, file paths or request data."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import tempfile
import time
from pathlib import Path

logger = logging.getLogger(__name__)


def identifier(value: str | Path) -> str:
    return hashlib.sha256(str(value).encode("utf-8", "replace")).hexdigest()


class NumericCache:
    """Bound local history. Accept only our known numeric fields when loading."""

    def __init__(self, path: Path, fields: set[str]):
        self.path = path
        self.entries = {}
        self.dirty = False
        self.last_write = time.monotonic()
        try:
            if path.stat().st_size > 1_000_000:
                return
            data = json.loads(path.read_text("utf-8"))
            if not isinstance(data, dict):
                return
            for key, record in data.items():
                if (re.fullmatch("[a-f0-9]{64}", key) and isinstance(record, dict)
                        and record.keys() == fields | {"updated_at"}
                        and all(isinstance(v, (int, float)) and 0 <= v <= 2**64
                                and math.isfinite(v) for v in record.values())):
                    self.entries[key] = record
            self._prune()
        except (OSError, ValueError, RecursionError):
            pass

    def _prune(self):
        cutoff = time.time() - 30 * 86400
        newest = sorted(self.entries, key=lambda k: self.entries[k]["updated_at"], reverse=True)
        for i, key in enumerate(newest):
            if i >= 256 or self.entries[key]["updated_at"] < cutoff:
                del self.entries[key]

    def put(self, key: str, **record):
        self.entries[key] = dict(record, updated_at=time.time())
        self.dirty = True
        if len(self.entries) > 300:
            self._prune()

    def save(self, *, force=False):
        now = time.monotonic()
        if not self.dirty or (not force and now - self.last_write < 15):
            return
        self.last_write = now
        self._prune()
        tmp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with tempfile.NamedTemporaryFile("w", dir=self.path.parent, delete=False) as f:
                tmp = Path(f.name)
                json.dump(self.entries, f, allow_nan=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            self.dirty = False
        except (OSError, ValueError):
            logger.warning("Could not save performance data")
        finally:
            if tmp:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass


class DownloadMetricsTracker:
    """Accumulate only observed active intervals, never downtime between launches."""

    def __init__(self, cache_file: Path | None = None):
        self.cache_file = cache_file or Path.home() / ".aria2" / "hydownload_metrics.json"
        self._cache = NumericCache(self.cache_file, {"seconds", "peak", "done", "measured", "finished"})
        self._active: dict[str, float] = {}

    def update(self, metric_key: str | Path, speed: int, done: int, total: int,
               is_meta: bool, is_complete: bool, active: bool = True) -> tuple[float, int, int]:
        if is_meta or not metric_key:
            return 0.0, 0, 0
        key = identifier(metric_key)
        now = time.monotonic()
        previous = self._active.pop(key, None)
        row = self._cache.entries.get(key, {})
        if done < row.get("done", 0):
            row, previous = {}, None
        if active and not is_complete:
            self._active[key] = now
        elif previous is None and (not is_complete or row.get("finished") or not row):
            # Already-stopped items are returned on every poll. Do not create
            # fresh entries or write them to disk when no activity was observed.
            return self.get_metrics(metric_key)

        seconds = row.get("seconds", 0.0)
        measured = row.get("measured", 0)
        # A restored partial file isn't evidence of bytes transferred in this run.
        if previous is not None and key in self._cache.entries:
            seconds += max(0.0, now - previous)
            measured += done - row["done"]
        self._cache.put(key, seconds=seconds, done=done, measured=measured,
                        peak=max(speed, row.get("peak", 0)), finished=int(is_complete))
        self._cache.save(force=is_complete or not active)
        return self.get_metrics(metric_key)

    def discard(self, gid: str):
        self._active.pop(identifier(gid), None)

    def get_metrics(self, gid: str | Path) -> tuple[float, int, int]:
        row = self._cache.entries.get(identifier(gid), {})
        seconds = row.get("seconds", 0.0)
        avg = int(row["measured"] / seconds) if seconds else 0
        return seconds, avg, int(row.get("peak", 0))

    def close(self):
        self._cache.save(force=True)
        self._active.clear()
