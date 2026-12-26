"""Stable job IDs and replay of unfinished, non-sensitive transfers."""

from __future__ import annotations

import hashlib
import http.client
import secrets
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from download_controller import DownloadStats, DownloadType
from hydownload.storage.database import persistent_source


class ActionError(Exception):
    """Safe, user-facing error with no URLs, headers, or RPC content."""


def snapshot(st):
    # Explicit allowlist. In particular never serialize aria2 error messages.
    return {
        k: getattr(st, k)
        for k in (
            "name",
            "status",
            "files",
            "progress",
            "total_bytes",
            "completed_bytes",
            "duration_seconds",
            "avg_speed",
            "max_speed",
            "is_torrent",
            "file_names",
            "selected_files",
            "is_metadata",
        )
        if hasattr(st, k)
    }


def inactive(row):
    args: dict[str, Any] = dict(
        total_bytes=0,
        completed_bytes=0,
        progress=0.0,
        connections=0,
        num_peers=0,
        num_seeders=0,
        download_speed=0,
        upload_speed=0,
        eta_seconds=None,
    )
    allowed = {f.name for f in fields(DownloadStats)}
    args.update({k: v for k, v in row["snapshot"].items() if k in allowed})
    if args["status"] == "error":
        args["error_message"] = "Transfer failed. Try again or supply a fresh link."
    return DownloadStats(gid=row["gid"], **args)


def validator(url, local=False):
    """Strong representation validator for manual HTTP link replacement.
    Never persist the header itself or follow redirects with private data.
    """
    if urllib.request.getproxies() and not urllib.request.proxy_bypass(urlsplit(url).hostname or ""):
        return ""
    p = urlsplit(url)
    if p.scheme not in ("https", "http") or not p.hostname or p.username or p.password:
        return ""
    from hydownload.guard import connection
    try:
        conn = connection(url, timeout=2, local=local)
    except ValueError:
        return ""
    try:
        conn.request("HEAD", (p.path or "/") + ("?" + p.query if p.query else ""))
        resp = conn.getresponse()
        tag = resp.getheader("ETag", "")
        size = resp.getheader("Content-Length", "")
        if resp.status == 200 and tag.startswith('"') and tag.endswith('"') and size.isdigit():
            return hashlib.sha256(f"{p.scheme} {p.netloc} {tag} {size}".encode()).hexdigest()
    except (OSError, http.client.HTTPException, ValueError):
        pass
    finally:
        conn.close()
    return ""


class Transfers:
    def __init__(self, ctrl, journal):
        self.ctrl = ctrl
        self.local = getattr(ctrl, "local", False) is True
        self.journal = journal
        self.rows = {r["gid"]: r for r in journal.records()}
        self.urls = {g: r["source"] for g, r in self.rows.items() if r["source"]}
        self.live = set()
        self.last_flush = {}
        self.position = max((r["position"] for r in self.rows.values()), default=-1)
        self.headers = {}
        self.checks = {}
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="file-validator")

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.checks.clear()

    def restore(self):
        self.live.clear()
        for gid, row in list(self.rows.items()):
            status = row["snapshot"]["status"]
            if not row["source"] and status != "complete":
                row["snapshot"]["status"] = "authentication required"
                self.journal.put(row)
                continue
            if status in ("complete", "error", "removed", "authentication required", "paused"):
                continue
            self._launch(row, restoring=True)

    def _launch(self, row, restoring=False):
        gid = row["gid"]
        url = self.urls.get(gid)
        if not url:
            row["snapshot"]["status"] = "authentication required"
            self.journal.put(row)
            return
        opts = dict(self.headers.get(gid, {}), gid=gid)
        snap = row["snapshot"]
        if row.get("request_id"):
            opts["_browser"] = True
        if snap.get("is_torrent") and snap.get("files"):
            opts["_resume"] = True
        if snap.get("selected_files") and snap.get("is_torrent"):
            opts["select-file"] = ",".join(map(str, snap["selected_files"]))
        paths = snap.get("files", [])
        if paths and not snap.get("is_torrent") and url.startswith(("http://", "https://")):
            f = Path(paths[0])
            if (
                f.name
                and f.parent.resolve() == Path(row["folder"]).resolve()
                and Path(str(f) + ".aria2").is_file()
            ):
                opts["out"] = f.name
                opts["auto-file-renaming"] = "false"
        try:
            dl = self.ctrl.add(url, download_dir=row["folder"], options=opts)
        except Exception as exc:
            snap["status"] = "error"
            self.journal.put(row)
            if not restoring:
                raise ActionError("Couldn't queue transfer. Check the link, folder and engine.") from exc
            return
        if dl.gid != gid:
            self.rekey(gid, dl.gid)
        self.live.add(dl.gid)
        # Private links need an identity check before replacing an expired locator.
        if (
            not row["source"]
            and not row["validator"]
            and dl.gid not in self.headers
            and url.startswith(("https://", "http://"))
        ):
            self.checks[dl.gid] = self.pool.submit(validator, url, self.local)
        snap["status"] = "waiting"
        self.journal.put(row)
        return dl.gid

    def rekey(self, old, new):
        row = self.rows.pop(old)
        row["gid"] = new
        self.rows[new] = row
        if old in self.urls:
            self.urls[new] = self.urls.pop(old)
        if old in self.headers:
            self.headers[new] = self.headers.pop(old)
        self.live.discard(old)
        self.live.add(new)
        self.checks.pop(old, None)
        self.journal.put(row)

    def add(self, url, folder, options=None, request_id=None):
        url = url.strip()
        if request_id:
            for row in self.rows.values():
                if row["request_id"] == request_id:
                    if row["snapshot"]["status"] == "error":
                        raise ActionError("Previous request failed")
                    return row["gid"]
        try:
            dtype = DownloadType.detect(url)
            p = urlsplit(url)
            if dtype == DownloadType.HTTP and (not p.hostname or p.username or p.password):
                raise ValueError
        except (ValueError, OSError) as exc:
            raise ActionError("Enter a valid HTTP link, magnet or local torrent file.") from exc
        for g, u in self.urls.items():
            if u == url and self.rows[g]["snapshot"]["status"] not in ("complete", "error", "removed"):
                raise ActionError("This transfer is already queued.")
        gid = secrets.token_hex(8)
        source = persistent_source(url, bool(options))
        self.position += 1
        name = Path(p.path).name if source else "Private download"
        row = dict(
            uid=uuid4().hex,
            gid=gid,
            folder=str(folder),
            position=self.position,
            source=source,
            request_id=request_id,
            validator="",
            snapshot={"name": name or "Resolving…", "status": "waiting"},
        )
        self.journal.put(row)
        self.rows[gid] = row
        self.urls[gid] = url
        if options:
            self.headers[gid] = options
        return self._launch(row)

    def retry(self, gid, url=None):
        row = self.rows[gid]
        snap = row["snapshot"]
        if snap["status"] == "complete":
            return
        if url is not None:
            p = urlsplit(url)
            if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
                raise ActionError("Enter a fresh HTTP or HTTPS link.")
            if snap.get("is_torrent"):
                raise ActionError("Add the original torrent or magnet instead.")
            if snap.get("completed_bytes") or any(
                Path(str(f) + ".aria2").exists() for f in snap.get("files", [])
            ):
                if not row["validator"] or validator(url, self.local) != row["validator"]:
                    raise ActionError(
                        "File identity could not be confirmed. Add a new transfer in another folder to keep the partial file."
                    )
            if not snap.get("completed_bytes"):
                row["validator"]=""
            self.urls[gid] = url
            row["source"] = persistent_source(url)
            self.headers.pop(gid, None)
        if not self.urls.get(gid):
            raise ActionError("This download needs a fresh link.")
        if gid in self.live:
            self.ctrl.cancel(gid)
        self.rekey(gid, secrets.token_hex(8))
        self._launch(row)

    def forget(self, gid):
        if gid in self.live:
            self.ctrl.cancel(gid)
        self.checks.pop(gid, None)
        self.journal.remove(self.rows[gid]["uid"])
        self.rows.pop(gid)
        self.live.discard(gid)
        self.urls.pop(gid, None)
        self.headers.pop(gid, None)

    def reconcile(self, stats, force=False):
        now = time.monotonic()
        for g, task in list(self.checks.items()):
            if task.done():
                self.checks.pop(g)
                if task.exception() is None and g in self.rows:
                    self.rows[g]["validator"] = task.result()
                    self.journal.put(self.rows[g])
        seen = {s.gid: s for s in stats}
        for s in stats:
            if s.gid in self.rows and s.followed_by:
                target = s.followed_by[0]
                if target not in self.rows:
                    self.rekey(s.gid, target)
        result = []
        for gid, row in self.rows.items():
            if gid in self.live and gid in seen:
                st = seen[gid]
                if st.status == "removed":
                    self.live.discard(gid)
                    row["snapshot"]["status"] = "error"
                    self.journal.put(row)
                    result.append(inactive(row))
                    continue
                new = snapshot(st)
                if st.seeding:
                    new["status"] = "complete"
                old = row["snapshot"]
                changed = old["status"] != new["status"] or old.get("files") != new.get("files")
                row["snapshot"] = new
                if changed or force or (not st.is_complete and now - self.last_flush.get(gid, 0) > 5):
                    self.journal.put(row)
                    self.last_flush[gid] = now
                if st.is_complete:
                    self.headers.pop(gid, None)
                    if not row["source"]:
                        self.urls.pop(gid, None)
                result.append(st)
            else:
                result.append(inactive(row))
        return result
