"""The worker alone owns the engine, database journal and queue mutations."""

from __future__ import annotations

import logging
import queue
import threading
import time
from contextlib import suppress
from pathlib import Path

from PyQt6.QtCore import QThread, pyqtSignal

from app_state import load_preferences
from browser_interceptor import BrowserInterceptorServer
from download_controller import DownloadController
from engine_manager import Aria2Engine
from hydownload.archives.volumes import check_parts, safe_destination
from hydownload.browser.handoff import enqueue
from hydownload.downloads.recovery import ActionError, Transfers
from hydownload.storage.database import Journal
from queue_manager import partition_pasted_links
from repack_manager import RepackManager, RepackStatus

log = logging.getLogger(__name__)


class Backend(QThread):
    updated = pyqtSignal(list, dict, list)
    error = pyqtSignal(str)
    notice = pyqtSignal(str, str)
    ready = pyqtSignal(int, bool)
    stopped = pyqtSignal()

    def __init__(self, download_dir, pairing_token, parent=None, *, port=6801, engine_factory=Aria2Engine):
        super().__init__(parent)
        self.folder = Path(download_dir)
        self.token = pairing_token
        self.port = port
        self.engine_factory = engine_factory
        self.commands: queue.Queue[tuple[str, tuple]] = queue.Queue()
        self.stopping = threading.Event()
        self.mode = "Smart Balance"
        self.config = (self.mode, "", False)
        self.latest = {}
        self.archive_state = {}
        self.activity = []
        self.engine: Aria2Engine
        self.ctrl: DownloadController
        self.journal: Journal
        self.archive: RepackManager
        self.server: BrowserInterceptorServer
        self.retry_at: dict[str, tuple[int, float]] = {}
        self.paused_all = False

    def submit(self, action, *args):
        if not self.stopping.is_set():
            self.commands.put((action, args))
        elif action == "browser":
            args[-1].set_result((False, "Closing"))

    def stop(self):
        self.stopping.set()
        self.commands.put(("stop", ()))

    def run(self):
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            self.journal = Journal()
            try:
                self.journal.import_previous(self.folder)
            except (ValueError, AttributeError, KeyError, TypeError, UnicodeError):
                self.error.emit(
                    "Old queue could not be imported. Original files are unchanged. Repair the old queue and restart to retry."
                )
            self.activity = self.journal.events()
            prefs = load_preferences()
            self.config = (
                prefs.get("mode", "Smart Balance"),
                prefs.get("endpoint", ""),
                prefs.get("seed", False),
            )
            self.engine = self.engine_factory(download_dir=self.folder).start()
            self._connect()
            self._listen()
            self._loop()
        except Exception as exc:
            log.error("Backend startup failed (%s)", type(exc).__name__)
            self.error.emit(
                "Could not start downloads. Check the download folder, saved queue and aria2 installation."
            )
        finally:
            self.stopping.set()
            while not self.commands.empty():
                action, args = self.commands.get()
                if action == "browser":
                    args[-1].cancel()
            if hasattr(self, "server"):
                self.server.stop()
            if hasattr(self, "archive"):
                self.archive.stop()
            if hasattr(self, "ctrl"):
                with suppress(Exception):
                    self._poll(force=True, final=True)
                with suppress(Exception):
                    self.ctrl.close()
            if hasattr(self, "jobs"):
                self.jobs.close()
            if hasattr(self, "engine"):
                self.engine.stop()
            if hasattr(self, "journal"):
                self.journal.close()
            self.stopped.emit()

    def _connect(self):
        self.ctrl = DownloadController(self.engine)
        self.ctrl.configure(*self.config)
        self.mode = self.config[0]
        self.jobs = Transfers(self.ctrl, self.journal)
        self.restored = [g for g, r in self.jobs.rows.items() if r["snapshot"]["status"] == "complete"]
        self.jobs.restore()
        self.archive = RepackManager(self.ctrl, self.folder)
        self.archive.load_serialized(self.journal.groups())
        for group in self.archive.groups.values():
            group.parallelism = {"Background": 1, "Maximum Speed": 4}.get(self.mode, 2)
        # Rebind only app-owned groups. Restored ordinary downloads are separate.
        self.archive.rebind_restored_downloads([])
        self.archive_state = {g.group_id: g.status for g in self.archive.get_groups_snapshot()}
        self._event("Download engine connected")

    def _listen(self):
        if hasattr(self, "server"):
            self.server.stop()
        self.server = BrowserInterceptorServer(
            self.port, lambda d: enqueue(self.submit, d), self.token
        ).start()
        self.ready.emit(self.engine.rpc_port, self.server.is_running)

    def _event(self, message):
        self.journal.log(message)
        self.activity = self.journal.events()

    def _loop(self):
        deadline = 0.0
        failed = False
        while not self.stopping.is_set():
            if time.monotonic() >= deadline:
                try:
                    if not self.engine.is_running:
                        self.archive.stop()
                        self.journal.save_groups(self.archive.to_serializable())
                        self.jobs.close()
                        self.ctrl.close()
                        self.engine.restart()
                        self._connect()
                    self._poll()
                    if failed:
                        self.ready.emit(self.engine.rpc_port, self.server.is_running)
                    failed = False
                except Exception as exc:
                    if not failed:
                        self.ready.emit(0, self.server.is_running)
                        self.error.emit("Queue refresh failed. Retrying automatically.")
                        log.warning("Refresh failed (%s)", type(exc).__name__)
                    failed = True
                deadline = time.monotonic() + (2 if failed else 0.6 if self.busy else 2.5)
            try:
                action, args = self.commands.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                continue
            if self.stopping.is_set():
                if action == "browser":
                    args[-1].cancel()
                return
            try:
                self._execute(action, *args)
                self.journal.save_groups(self.archive.to_serializable())
                deadline = 0
            except ActionError as exc:
                self.error.emit(str(exc))
            except Exception as exc:
                log.warning("Queue operation %s failed (%s)", action, type(exc).__name__)
                self.error.emit("Could not complete the action. Check the transfer and destination.")

    def _poll(self, force=False, final=False):
        stats = self.ctrl.get_all_stats()
        info = self.ctrl.get_global_stats()
        self.latest = {s.gid: s for s in stats}
        if not final:
            self.ctrl.tick(stats, info)
            parallelism = 1 if self.mode == "Background" else 4 if self.mode == "Maximum Speed" else 2
            if info.get("balance_status") == "Reducing latency":
                parallelism = 1
            self.archive.update_status(self.latest, parallelism)
        standalone = self.jobs.reconcile(stats, force)
        self.journal.save_groups(self.archive.to_serializable())
        if not final:
            self._retries(standalone)
        if final:
            return
        groups = self.archive.get_groups_snapshot()
        grouped = {p.gid for g in groups for p in g.parts}
        for g in groups:
            if g.status != self.archive_state.get(g.group_id):
                self.archive_state[g.group_id] = g.status
                if g.status in (RepackStatus.COMPLETED, RepackStatus.ERROR):
                    self.notice.emit(g.title, g.status_message)
                    self._event("Archive " + g.status.name.lower())
        self.busy = bool(
            info.get("num_active")
            or info.get("num_waiting")
            or any(g.status in (RepackStatus.EXTRACTING, RepackStatus.VERIFYING) for g in groups)
        )
        info["restored_gids"] = self.restored
        self.restored = []
        info.update(source_urls=dict(self.jobs.urls), activity=list(self.activity))
        self.updated.emit(standalone + [s for s in stats if s.gid in grouped], info, groups)

    def _retries(self, standalone):
        """Retry bounded transient errors only. Never replay an expired credential."""
        from dataclasses import replace

        for index, st in enumerate(standalone):
            row = self.jobs.rows[st.gid]
            uid = row["uid"]
            if st.is_complete:
                self.retry_at.pop(uid, None)
                continue
            if (
                self.paused_all
                or not st.is_error
                or str(st.error_code) not in {"2", "6", "19", "29"}
                or not row["source"].startswith(("http:", "https:"))
            ):
                continue
            count, deadline = self.retry_at.get(uid, (0, 0.0))
            if count >= 3:
                continue
            if not deadline:
                deadline = time.monotonic() + 5 * (2**count)
                self.retry_at[uid] = (count, deadline)
            standalone[index] = replace(st, status="retrying")
            if time.monotonic() >= deadline:
                self.retry_at[uid] = (count + 1, 0.0)
                try:
                    self.jobs.retry(st.gid)
                    self._event("Retrying a temporary transfer error")
                except ActionError:
                    self._event("Automatic retry failed")

    def _execute(self, action, *args):
        if action == "browser":
            url, opts, rid, ack = args
            if not ack.set_running_or_notify_cancel():
                return
            try:
                gid = self.jobs.add(url, self.folder, opts, rid)
            except Exception:
                ack.set_result((False, "Queue rejected the request"))
            else:
                ack.set_result((True, "queued:" + gid))
                self._event("Browser transfer accepted")
            return
        if action == "configure":
            folder, mode, endpoint, seed = args
            self.folder = Path(folder)
            self.mode = mode
            self.config = (mode, endpoint, seed)
            self.ctrl.configure(*self.config)
        elif action == "token":
            self.token = args[0]
            self._listen()
        elif action == "add":
            self._add(*args)
        elif action == "extract":
            try:
                self.archive.force_extract(args[0])
            except ValueError as exc:
                raise ActionError(str(exc)) from exc
        elif action == "refresh":
            self.jobs.retry(*args)
        elif action == "refresh_part":
            gid, filename, url = args
            from urllib.parse import urlsplit

            from repack_manager import extract_filename_from_url

            g = self.archive.groups[gid]
            p = next(p for p in g.parts if p.filename == filename)
            if p.completed or p.gid and p.gid in self.latest and not self.latest[p.gid].is_error:
                raise ActionError("Only failed or missing volumes can be replaced.")
            if urlsplit(url).scheme not in ("http", "https") or extract_filename_from_url(url) != filename:
                raise ActionError("Use a direct link with the same volume name.")
            if (g.download_dir / (filename + ".aria2")).exists():
                raise ActionError(
                    "Cannot confirm a partial volume's identity. Move it and its control file aside first."
                )
            if p.gid and p.gid in self.latest:
                self.ctrl.cancel(p.gid)
            p.gid = None
            p.url = url
            self.archive.start_group(gid)
        elif action == "select_files":
            if not self.ctrl.select_files(*args):
                raise ActionError("The engine could not change file selection.")
        elif action in ("pause_all", "resume_all"):
            self._all(action == "pause_all")
        elif action == "purge":
            items = [
                ("download", gid)
                for gid, r in self.jobs.rows.items()
                if r["snapshot"]["status"] == "complete"
            ]
            items.extend(
                ("repack_group", g.group_id)
                for g in self.archive.get_groups_snapshot()
                if g.status == RepackStatus.COMPLETED
            )
            self._selected("remove", items)
        elif action in ("pause", "resume", "remove", "retry"):
            self._selected(action, args[0])
        else:
            raise ActionError("Unsupported action")

    def _add(self, raw, folder, extract, verify, sequential):
        folder = Path(folder).expanduser().resolve()
        folder.mkdir(parents=True, exist_ok=True)
        clusters, singles = partition_pasted_links(raw, self.archive)
        errors = []
        for title, items in clusters.items():
            try:
                check_parts(items)
                dest = safe_destination(folder, title)
                if any(group.download_dir == dest for group in self.archive.groups.values()):
                    raise ValueError("Archive folder already belongs to another batch.")
            except ValueError as exc:
                errors.append(str(exc))
                continue
            group = self.archive.create_group(
                title, items, dest, auto_extract=extract, auto_verify=verify, sequential=sequential
            )
            group.parallelism = {"Background": 1, "Maximum Speed": 4}.get(self.mode, 2)
            self.journal.save_groups(self.archive.to_serializable())
            self.archive.start_group(group.group_id)
        for source in dict.fromkeys(singles):
            if self.stopping.is_set():
                break
            try:
                self.jobs.add(source, folder)
            except ActionError as exc:
                errors.append(str(exc))
        self._event("Add request processed")
        if errors:
            self.error.emit("\n".join(dict.fromkeys(errors)))

    def _all(self, pause):
        self.paused_all = pause
        for g in self.archive.groups.values():
            if g.status == RepackStatus.DOWNLOADING:
                g.paused = pause
        if pause:
            self.ctrl.pause_all()
        else:
            self.ctrl.resume_all()
            for gid, r in list(self.jobs.rows.items()):
                if gid not in self.jobs.live and r["snapshot"]["status"] == "paused" and r["source"]:
                    self.jobs.retry(gid)

    def _selected(self, action, items):
        for kind, gid in dict.fromkeys(items):
            if kind == "repack_part":
                group = next(
                    (
                        g
                        for g in self.archive.groups.values()
                        if any(p.gid == gid or p.filename == gid for p in g.parts)
                    ),
                    None,
                )
                if not group:
                    continue
                kind, gid = "repack_group", group.group_id
            if kind == "repack_group":
                g = self.archive.groups.get(gid)
                if g is None:
                    continue
                if action == "remove":
                    self.archive.cancel_processing(gid)
                    for p in g.parts:
                        if p.gid and p.gid in self.latest:
                            self.ctrl.cancel(p.gid)
                    with self.archive._lock:
                        self.archive.groups.pop(gid, None)
                elif action in ("resume", "retry", "pause"):
                    if g.status in (RepackStatus.COMPLETED, RepackStatus.VERIFYING, RepackStatus.EXTRACTING):
                        continue
                    g.paused = action == "pause"
                    for p in g.parts:
                        st = self.latest.get(p.gid)
                        if p.completed or not p.gid:
                            continue
                        if not st or st.is_error:
                            p.gid = None
                        elif g.paused and st.status != "paused":
                            self.ctrl.pause(p.gid)
                        elif not g.paused and st.status == "paused":
                            self.ctrl.resume(p.gid)
                    if not g.paused and g.status != RepackStatus.COMPLETED:
                        self.archive.start_group(gid)
            elif gid in self.jobs.rows:
                snap = self.jobs.rows[gid]["snapshot"]
                if action == "remove":
                    self.retry_at.pop(self.jobs.rows[gid]["uid"], None)
                    self.jobs.forget(gid)
                elif action == "retry" or (
                    action == "resume" and (gid not in self.jobs.live or snap["status"] == "error")
                ):
                    self.jobs.retry(gid)
                elif (
                    action == "pause"
                    and gid in self.jobs.live
                    and snap["status"] in ("active", "waiting", "fetching metadata")
                ):
                    self.ctrl.pause(gid)
                elif action == "resume" and snap["status"] == "paused":
                    self.ctrl.resume(gid)
        self._event(
            {
                "retry": "Retry requested",
                "remove": "Removed from library",
                "pause": "Pause requested",
                "resume": "Resume requested",
            }[action]
        )
