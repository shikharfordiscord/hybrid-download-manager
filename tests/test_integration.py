"""Exercise the app against a real aria2 daemon and loopback HTTP origin."""

from __future__ import annotations

import hashlib
import logging
import shutil
import socket
import ssl
import struct
import subprocess
import time
import zipfile
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

import pytest

from benchmarks.local_origin import MIB, OFFLINE_ARIA2_ARGS, LocalOrigin, Route, deterministic_bytes
from download_controller import DownloadController
from engine_manager import Aria2Engine
from hydownload.downloads.recovery import Transfers
from hydownload.storage.database import Journal
from repack_manager import RepackManager, RepackStatus


def eventually(sample, accept, timeout=12.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = sample()
        if accept(value):
            return value
        time.sleep(0.04)
    pytest.fail(f"Timed out after {timeout} seconds; last value was {value!r}")


def sha256(path):
    with Path(path).open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


@pytest.fixture
def real_engine(aria2_executable, tmp_path):
    def create(destination=None, *, extra_args=(), secret=None, connections=16):
        return Aria2Engine(
            download_dir=destination or tmp_path / "downloads",
            aria2c_path=aria2_executable,
            rpc_secret=secret,
            connections=connections,
            splits=connections,
            allow_loopback=True, extra_args=[*OFFLINE_ARIA2_ARGS, *extra_args],
        )

    return create


def wait_for_transfer(controller, gid):
    return eventually(
        lambda: controller.get_stats(gid),
        lambda stats: stats.status in {"complete", "error", "removed"},
    )


@pytest.mark.parametrize("ranges", [True, False], ids=["ranges", "full-response"])
def test_http_hash_path_type_and_metrics(real_engine, local_origin, ranges):
    payload = deterministic_bytes(8 * MIB)
    # Simulate a CDN's redirect and filename override, which are common with browser downloads.
    local_origin.routes["/initial"] = Route(b"", status=302, redirect_to="/data")
    local_origin.routes["/data"] = Route(payload, ranges=ranges, bytes_per_second=4 * MIB,
                                           filename="served filename.bin")
    with real_engine() as engine:
        ctrl = DownloadController(engine)
        item = ctrl.add(local_origin.url("/initial"), options={
            "split": "4", "max-connection-per-server": "4", "min-split-size": "1M",
        })
        eventually(lambda: ctrl.get_stats(item.gid), lambda stats: stats.download_speed > 0)
        done = wait_for_transfer(ctrl, item.gid)
        assert done.is_complete, done.error_message
        assert done.progress == 100
        assert done.completed_bytes == len(payload)
        assert done.duration_seconds > 0
        assert done.avg_speed > 0
        assert done.max_speed > 0
        assert done.files and isinstance(done.files[0], str)
        output = engine.download_dir / "served filename.bin"
        assert Path(done.files[0]) == output
        assert sha256(output) == hashlib.sha256(payload).hexdigest()
        assert not output.with_suffix(".bin.aria2").exists()
    requests = local_origin.snapshot()["requests"]
    if ranges:
        assert any(path == "/data" and status == 206 for path, _, _, status in requests)
    else:
        assert all(status != 206 for _, _, _, status in requests)


def test_active_transfer_resumes_after_engine_restart(real_engine, local_origin, tmp_path):
    payload = deterministic_bytes(8 * MIB)
    path = "/resume.bin"
    local_origin.routes[path] = Route(payload, bytes_per_second=2 * MIB)
    options = {"split": "1", "max-connection-per-server": "1"}
    destination = tmp_path / "resume-target"
    with real_engine(destination, extra_args=("--auto-save-interval=1",)) as engine:
        ctrl = DownloadController(engine)
        first = ctrl.add(local_origin.url(path), options=options)
        partial = eventually(lambda: ctrl.get_stats(first.gid), lambda stats: stats.completed_bytes >= 2 * MIB)
        assert 0 < partial.completed_bytes < len(payload)
        assert ctrl.pause(first.gid)
        paused = eventually(lambda: ctrl.get_stats(first.gid), lambda stats: stats.status == "paused")
        assert 0 < paused.completed_bytes < len(payload)
        assert (destination / "resume.bin.aria2").is_file()
    request_count = len(local_origin.snapshot()["requests"])
    with real_engine(destination) as engine:
        ctrl = DownloadController(engine)
        assert ctrl.get_all_stats() == []
        resumed = ctrl.add(local_origin.url(path), options={**options, "out": "resume.bin", "auto-file-renaming": "false"})
        assert resumed.gid != first.gid
        done = wait_for_transfer(ctrl, resumed.gid)
        assert done.is_complete, done.error_message
        assert sha256(destination / "resume.bin") == hashlib.sha256(payload).hexdigest()
    requests_after_restart = local_origin.snapshot()["requests"][request_count:]
    assert any(
        file_path == path and method == "GET" and status == 206 and int(header.split("=")[1].split("-")[0]) > 0
        for file_path, method, header, status in requests_after_restart
    )


def test_active_journal_job_resumes_with_same_id_and_filename(real_engine, local_origin, tmp_path):
    payload = deterministic_bytes(8 * MIB)
    route = "/replayed"  # extensionless redirector uses the guarded response filename
    local_origin.routes[route] = Route(payload, bytes_per_second=2 * MIB, filename="archive name.bin")
    destination = tmp_path / "replay target"
    journal_path = tmp_path / "journal.sqlite3"

    with closing(Journal(journal_path)) as journal, real_engine(destination, connections=1) as engine:
        ctrl = DownloadController(engine)
        transfers = Transfers(ctrl, journal)
        gid = transfers.add(local_origin.url(route), destination)
        partial = eventually(lambda: ctrl.get_stats(gid), lambda stats: stats.completed_bytes >= 2 * MIB)
        assert partial.status == "active"
        transfers.reconcile([partial], force=True)
        assert journal.records()[0]["snapshot"]["status"] == "active"
    assert (destination / "archive name.bin.aria2").exists()
    request_count = len(local_origin.snapshot()["requests"])

    with closing(Journal(journal_path)) as journal, real_engine(destination, connections=1) as engine:
        ctrl = DownloadController(engine)
        transfers = Transfers(ctrl, journal)
        transfers.restore()
        done = wait_for_transfer(ctrl, gid)
        assert done.is_complete, done.error_message
        transfers.reconcile([done], force=True)
        assert [row["gid"] for row in journal.records()] == [gid]
        assert journal.records()[0]["snapshot"]["status"] == "complete"
        assert Path(done.files[0]) == destination / "archive name.bin"
        assert sha256(done.files[0]) == hashlib.sha256(payload).hexdigest()
    new_requests = local_origin.snapshot()["requests"][request_count:]
    assert any(method == "GET" and status == 206 and header.split("=")[1].split("-")[0] != "0"
               for path, method, header, status in new_requests if path == route)


@pytest.mark.parametrize("status", [403, 404])
def test_http_errors_surface_without_false_completion(real_engine, local_origin, status):
    local_origin.routes["/missing.bin"] = Route(b"", status=status)
    with real_engine() as engine:
        ctrl = DownloadController(engine)
        item = ctrl.add(local_origin.url("/missing.bin"), options={"max-tries": "1"})
        error = wait_for_transfer(ctrl, item.gid)
        assert error.is_error
        assert not error.is_complete
        assert error.error_message
        assert error.completed_bytes == 0
        assert not (engine.download_dir / "missing.bin").exists()


def test_headers_work_without_secrets_in_logs_or_session_files(real_engine, local_origin, caplog, tmp_path):
    caplog.set_level(logging.INFO)
    secrets = {
        "rpc": "fake-rpc-marker-31937", "query": "fake-query-marker-81993",
        "cookie": "fake-cookie-marker-11825", "referrer": "fake-referrer-marker-45781",
    }
    origin = local_origin.url("")
    payload = deterministic_bytes(MIB)
    path = "/authenticated.bin"
    referer = f"{origin}/page?token={secrets['referrer']}"
    cookie = f"qa={secrets['cookie']}"
    local_origin.routes[path] = Route(payload, required_headers=(("Cookie", cookie), ("Referer", referer)))
    journal_path = tmp_path / "private.sqlite3"
    with closing(Journal(journal_path)) as journal, real_engine(secret=secrets["rpc"]) as engine:
        ctrl = DownloadController(engine)
        transfers = Transfers(ctrl, journal)
        gid = transfers.add(
            f"{origin}{path}?token={secrets['query']}",
            engine.download_dir,
            options={"header": f"Cookie: {cookie}", "referer": referer, "max-tries": "1"},
        )
        done = wait_for_transfer(ctrl, gid)
        assert done.is_complete, done.error_message
        assert sha256(done.files[0]) == hashlib.sha256(payload).hexdigest()
        transfers.reconcile([done], force=True)
        assert journal.records()[0]["source"] == ""
        ctrl.close()
    log = caplog.text
    assert all(secret not in log for secret in secrets.values())
    aria_state = Path.home() / ".aria2"
    assert not list(aria_state.glob("*.session"))
    for state_file in [journal_path, *aria_state.glob("*.json")]:
        assert all(secret.encode() not in state_file.read_bytes() for secret in secrets.values())


def test_interrupted_private_download_requests_a_fresh_link(real_engine, local_origin, tmp_path):
    payload = deterministic_bytes(4 * MIB)
    path = "/private.bin"
    local_origin.routes[path] = Route(payload, bytes_per_second=MIB)
    journal_path = tmp_path / "resume-private.sqlite3"
    destination = tmp_path / "private-downloads"
    signed_url = local_origin.url(path) + "?sig=fake-expiring-signed-url"

    with closing(Journal(journal_path)) as journal, real_engine(destination, connections=1) as engine:
        ctrl = DownloadController(engine)
        transfers = Transfers(ctrl, journal)
        gid = transfers.add(signed_url, destination)
        active = eventually(lambda: ctrl.get_stats(gid), lambda stats: stats.completed_bytes >= MIB)
        assert active.status == "active"
        transfers.reconcile([active], force=True)
    assert b"fake-expiring-signed-url" not in journal_path.read_bytes()
    request_count = len(local_origin.snapshot()["requests"])

    with closing(Journal(journal_path)) as journal, real_engine(destination, connections=1) as engine:
        ctrl = DownloadController(engine)
        transfers = Transfers(ctrl, journal)
        transfers.restore()
        [restored] = transfers.reconcile(ctrl.get_all_stats())
        assert restored.gid == gid
        assert restored.status == "authentication required"
        assert ctrl.get_all_stats() == []
    assert len(local_origin.snapshot()["requests"]) == request_count
    assert (destination / "private.bin.aria2").exists()


def test_authenticated_https_rejects_untrusted_certificate(real_engine, tmp_path):
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("openssl is required to create a loopback-only test certificate")
    crt = tmp_path / "loopback.crt"
    key = tmp_path / "loopback.key"
    subprocess.run([
        openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
        "-keyout", str(key), "-out", str(crt),
    ], capture_output=True, check=True, timeout=10)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(crt, key)
    with LocalOrigin(ssl_context=tls) as origin, real_engine() as engine:
        origin.routes["/protected.bin"] = Route(b"fixture")
        ctrl = DownloadController(engine)
        item = ctrl.add(origin.url("/protected.bin"), options={
            "header": "Cookie: qa=fake-tls-credential", "max-tries": "1",
        })
        error = wait_for_transfer(ctrl, item.gid)
        assert error.is_error
        assert not origin.snapshot()["requests"]
        assert not (engine.download_dir / "protected.bin").exists()


def test_downloaded_split_zip_is_verified_and_extracted(real_engine, local_origin, tmp_path):
    archive_input = tmp_path / "payload.zip"
    first_content = deterministic_bytes(MIB) + b"first end"
    second_content = deterministic_bytes(MIB // 2) + b"second end"
    with zipfile.ZipFile(archive_input, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("first.bin", first_content)
        archive.writestr("nested/second.bin", second_content)
    body = archive_input.read_bytes()
    pieces = [body[: len(body) // 2], body[len(body) // 2 :]]
    destination = tmp_path / "split downloads"
    destination.mkdir()
    parts = []
    checksum_lines = []
    for index, data in enumerate(pieces, 1):
        name = f"payload.zip.{index:03d}"
        local_origin.routes[f"/{name}"] = Route(data, bytes_per_second=4 * MIB)
        parts.append(local_origin.url(f"/{name}"))
        checksum_lines.append(f"{hashlib.sha256(data).hexdigest()}  {name}\n")
    (destination / "payload.sha256").write_text("".join(checksum_lines), encoding="utf-8")

    with real_engine(destination) as engine:
        ctrl = DownloadController(engine)
        manager = RepackManager(ctrl, destination)
        if not manager._seven_zip_bin or "7z" not in Path(manager._seven_zip_bin).name:
            pytest.skip("7z or 7zz is required for split ZIP extraction")
        title, links = next(iter(manager.parse_links_blob("\n".join(parts)).items()))
        group = manager.create_group(title, links, download_dir=destination, sequential=False)
        manager.start_group(group.group_id)

        def group_status():
            manager.update_status()
            return group.status

        eventually(group_status, lambda status: status in (RepackStatus.COMPLETED, RepackStatus.ERROR))
        assert group.status == RepackStatus.COMPLETED, group.status_message
        assert group.status_message == "Extracted (checksum verified)"
        assert (group.extract_dir / "first.bin").read_bytes() == first_content
        assert (group.extract_dir / "nested" / "second.bin").read_bytes() == second_content
        assert local_origin.snapshot()["peak_parallel_files"] == 2


def bencode(value):
    if isinstance(value, int):
        return f"i{value}e".encode()
    if isinstance(value, bytes):
        return str(len(value)).encode() + b":" + value
    return b"d" + b"".join(bencode(key) + bencode(value[key]) for key in sorted(value)) + b"e"


@pytest.mark.parametrize("magnet", [False, True], ids=["torrent-file", "magnet-metadata"])
def test_local_torrent_with_controlled_peer(real_engine, local_origin, tmp_path, aria2_executable, magnet):
    payload = deterministic_bytes(2 * MIB)
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "fixture.bin").write_bytes(payload)
    info = {
        b"length": len(payload), b"name": b"fixture.bin", b"piece length": MIB,
        b"pieces": hashlib.sha1(payload[:MIB]).digest() + hashlib.sha1(payload[MIB:]).digest(),
    }
    tracker = local_origin.url("/announce")
    torrent = tmp_path / "fixture.torrent"
    torrent.write_bytes(bencode({b"announce": tracker.encode(), b"info": info}))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        seed_port = sock.getsockname()[1]
    peers = socket.inet_aton("127.0.0.1") + struct.pack("!H", seed_port)
    local_origin.routes["/announce"] = Route(bencode({b"interval": 15, b"peers": peers}))
    cmd = [
        aria2_executable, *OFFLINE_ARIA2_ARGS, f"--listen-port={seed_port}", f"--dir={seed_dir}",
        "--bt-seed-unverified=true", "--seed-time=2", "--seed-ratio=0", str(torrent),
    ]
    with subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as seed:
        try:
            eventually(lambda: local_origin.snapshot()["requests"], bool)
            assert seed.poll() is None
            with real_engine() as engine:
                ctrl = DownloadController(engine)
                source = torrent
                if magnet:
                    hash_hex = hashlib.sha1(bencode(info)).hexdigest()
                    source = f"magnet:?xt=urn:btih:{hash_hex}&tr={quote(tracker, safe='')}"
                item = ctrl.add(source)
                if magnet:
                    metadata = eventually(lambda: ctrl.get_stats(item.gid), lambda stats: stats.followed_by)
                    assert metadata.is_metadata
                    assert metadata.files == []
                    item = engine.client.get_download(metadata.followed_by[0])
                done = wait_for_transfer(ctrl, item.gid)
                assert done.is_complete, done.error_message
                assert sha256(done.files[0]) == hashlib.sha256(payload).hexdigest()
                assert done.status == "complete"
                assert not list(engine.download_dir.glob("*.torrent"))
        finally:
            if seed.poll() is None:
                seed.terminate()
                try:
                    seed.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    seed.kill()


def test_native_file_uses_fresh_local_name(real_engine, local_origin):
    local_origin.routes["/guide.pdf"] = Route(b"second", filename="alternate.pdf")
    with real_engine() as engine:
        original = engine.download_dir / "guide.pdf"
        original.write_bytes(b"first")
        ctrl = DownloadController(engine)
        try:
            item = ctrl.add(local_origin.url("/guide.pdf"))
            done = wait_for_transfer(ctrl, item.gid)
            assert done.is_complete
            assert original.read_bytes() == b"first"
            assert (engine.download_dir / "guide (1).pdf").read_bytes() == b"second"
            assert not (engine.download_dir / "alternate.pdf").exists()
        finally:
            ctrl.close()
