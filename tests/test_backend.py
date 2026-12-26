import hashlib
import json
import threading
import time
import urllib.request
from types import SimpleNamespace

import pytest
from PyQt6.QtCore import Qt

from benchmarks.local_origin import OFFLINE_ARIA2_ARGS, Route
from engine_manager import Aria2Engine
from hydownload.archives.volumes import check_parts
from hydownload.backend import Backend
from hydownload.browser.handoff import enqueue
from hydownload.downloads.recovery import ActionError, Transfers
from hydownload.storage.database import Journal, persistent_source
from queue_manager import partition_pasted_links
from repack_manager import RepackManager, RepackStatus


def test_timeout_cannot_start_late_download():
    calls = []
    assert enqueue(lambda *args: calls.append(args), dict(url="https://example.org/f.zip"), 0.001)[0] is False
    assert not calls[0][-1].set_running_or_notify_cancel()


def test_duplicate_filenames_and_query_only():
    mgr = RepackManager(None)
    links = ["https://a.test/report.pdf", "https://b.test/report.pdf", "https://c.test/?id=3"]
    archives, singles = partition_pasted_links("\n".join(links), mgr)
    assert not archives and singles == links
    archives, _ = partition_pasted_links("https://a.test/a.part1.rar\nhttps://a.test/a.part3.rar", mgr)
    with pytest.raises(ValueError, match="Missing"):
        check_parts(next(iter(archives.values())))


def test_checksum_requires_complete_coverage(tmp_path):
    mgr = RepackManager(None, tmp_path)
    items = [dict(url="https://example.test/x", filename=f"example file.00{i}", part=i) for i in [1, 2]]
    for p in items:
        (tmp_path / p["filename"]).write_bytes(b"hello")
    g = mgr.create_group("test", items, download_dir=tmp_path, auto_extract=False)
    manifest = tmp_path / "volumes.sha256"
    lines = [hashlib.sha256(b"hello").hexdigest() + "  " + p["filename"] + "\n" for p in items]
    manifest.write_text(lines[0])
    mgr._post_process_worker(g)
    assert g.verified_parts == 1 and "partially verified" in g.status_message
    manifest.write_text("".join(lines))
    mgr._post_process_worker(g)
    assert g.verified_parts == 2 and g.status_message == "Completed (checksum verified)"
    (tmp_path / items[1]["filename"]).write_bytes(b"wrong")
    mgr._post_process_worker(g)
    assert g.status == RepackStatus.ERROR


def test_private_journal_and_replay(tmp_path):
    def add(url, download_dir, options):
        return SimpleNamespace(gid=options["gid"])

    db = tmp_path / "store"
    j = Journal(db)
    try:
        t = Transfers(SimpleNamespace(add=add), j)
        private = "https://e.test/abc?token=secret_marker"
        gid = t.add(private, tmp_path, {"header": "Cookie: dummy_marker"}, "request-one")
        assert t.add(private, tmp_path, request_id="request-one") == gid
        assert len(j.records()) == 1
        t.close()
        restored = Transfers(None, j)
        restored.restore()
        assert restored.reconcile([])[0].status == "authentication required"
        assert not restored.urls
        restored.close()
    finally:
        j.close()
    assert b"secret_marker" not in db.read_bytes() and b"dummy_marker" not in db.read_bytes()
    assert not persistent_source("https://u:p@example.test/file")
    assert not persistent_source("https://example.test/file?private")


def test_legacy_migration_does_not_requeue_history(tmp_path):
    active = "https://host.test/file?token=secret_marker"
    history = "https://host.test/old.zip"
    old = tmp_path / "hydownload_session_state.json"
    old.write_text(json.dumps(dict(gids_order=["x", "y"], source_urls={"x": active, "y": history})))
    (tmp_path / "hydownload.session").write_text(active + "\n header=Cookie: secret_marker\n")
    db = tmp_path / "store"
    j = Journal(db)
    j.import_previous(tmp_path)
    j.import_previous(tmp_path)
    assert [row["snapshot"]["status"] for row in j.records()] == ["authentication required", "paused"]
    j.close()
    assert b"secret_marker" not in db.read_bytes() and old.is_file()


def test_replacement_checks_strong_validator(tmp_path, local_origin):
    local_origin.routes["/a"] = Route(b"1234", response_headers=(("ETag", '"one"'),))
    local_origin.routes["/b"] = Route(b"1234", response_headers=(("ETag", '"two"'),))
    ctrl = SimpleNamespace(local=True,
        add=lambda *a, **kw: SimpleNamespace(gid=kw["options"]["gid"]), cancel=lambda gid: True
    )
    j = Journal(tmp_path / "db")
    t = Transfers(ctrl, j)
    try:
        gid = t.add(local_origin.url("/a?x=1"), tmp_path)
        t.checks[gid].result(timeout=4)
        t.reconcile([])
        t.rows[gid]["snapshot"]["completed_bytes"] = 1
        with pytest.raises(ActionError):
            t.retry(gid, local_origin.url("/b?x=2"))
        t.retry(gid, local_origin.url("/a?x=3"))
        assert list(t.urls.values()) == [local_origin.url("/a?x=3")]
    finally:
        t.close()
        j.close()


def test_real_worker_browser_round_trip(tmp_path, local_origin, aria2_executable, monkeypatch):
    import hydownload.backend as backend

    monkeypatch.setattr(backend, "Journal", lambda: Journal(tmp_path / "db"))
    monkeypatch.setattr(backend, "load_preferences", lambda: {})

    def factory(download_dir):
        return Aria2Engine(download_dir=download_dir, allow_loopback=True, extra_args=list(OFFLINE_ARIA2_ARGS))

    worker = Backend(tmp_path, "test-token-abcdefghijk", port=0, engine_factory=factory)
    local_origin.routes["/a.bin"] = Route(b"test data")
    updates = []
    errors = []
    ready = threading.Event()
    worker.ready.connect(lambda *args: ready.set(), Qt.ConnectionType.DirectConnection)
    worker.updated.connect(lambda *args: updates.append(args), Qt.ConnectionType.DirectConnection)
    worker.error.connect(errors.append, Qt.ConnectionType.DirectConnection)
    worker.start()
    try:
        assert ready.wait(8), errors
        worker.submit("configure", tmp_path, "Maximum Speed", "", False)
        req = urllib.request.Request(
            f"http://127.0.0.1:{worker.server.bound_port}/add",
            data=json.dumps({"requestId": "my-browser-123", "url": local_origin.url("/a.bin")}).encode(),
            headers={"X-HyDownload-Token": worker.server._server.session_token, "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=6) as response:
            body = json.load(response)
            assert response.status == 200 and "url" not in body
        with urllib.request.urlopen(req, timeout=6) as response:
            assert json.load(response) == body
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and not any(st.is_complete for a, _, _ in updates for st in a):
            time.sleep(0.04)
        stats, info, groups = updates[-1]
        assert not errors
        assert len(stats) == 1 and stats[0].is_complete and not groups
        assert info["mode"] == "Maximum Speed"
        assert (tmp_path / "a.bin").read_bytes() == b"test data"
        worker.submit("remove", [("download", stats[0].gid)])
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and updates[-1][0]:
            time.sleep(0.05)
        assert updates[-1][0] == [] and not errors
        assert (tmp_path / "a.bin").exists()
    finally:
        worker.stop()
        assert worker.wait(10000)


def test_oversized_volume_numbers_and_invalid_clipboard_links():
    from app_state import is_clipboard_download_url

    assert not is_clipboard_download_url("https://[broken/file.zip")
    with pytest.raises(ValueError, match="maximum"):
        check_parts([dict(filename="data.part9999999999.rar", part=9999999999)])


def test_corrupt_database_is_preserved(tmp_path):
    import sqlite3

    data = b"unreadable database" * 100
    db = tmp_path / "profile.sqlite3"
    db.write_bytes(data)
    with pytest.raises(sqlite3.DatabaseError):
        Journal(db)
    assert db.read_bytes() == data


def test_invalid_migration_rolls_back(tmp_path):
    j = Journal(tmp_path / "db")
    try:
        old = tmp_path / "hydownload_session_state.json"
        valid = {"group_id": "id", "status": "QUEUED", "parts": []}
        old.write_text(json.dumps({"repack_groups": [valid, {}]}))
        with pytest.raises(KeyError):
            j.import_previous(tmp_path)
        assert j.groups() == []
        old.write_text(json.dumps({"repack_groups": [valid]}))
        j.import_previous(tmp_path)
        assert j.groups() == [valid]
    finally:
        j.close()


def test_automatic_retry_obeys_pause_and_private_boundary(tmp_path, monkeypatch):
    from hydownload.downloads.recovery import inactive

    b = Backend(tmp_path, "local-test-token")
    clock = [1.0]
    monkeypatch.setattr("hydownload.backend.time.monotonic", lambda: clock[0])
    attempts = []
    b.jobs = SimpleNamespace(rows={}, retry=attempts.append)
    b._event = lambda message: None
    for gid, url in [("private", ""), ("public", "https://host.test/test.bin")]:
        b.jobs.rows[gid] = dict(uid=gid, gid=gid, source=url,
                               snapshot={"name": "file", "status": "error", "error_code": "2"})
    def sample():
        stats = [inactive(row) for row in b.jobs.rows.values()]
        b._retries(stats)
        return [s.status for s in stats]
    assert sample() == ["error", "retrying"]
    clock[0] = 8.0
    b.paused_all = True
    sample()
    assert attempts == []
    b.paused_all = False
    sample()
    assert attempts == ["public"]
