"""Performance and privacy contracts, isolated from the user's settings."""
import json
import logging
import os
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from download_controller import DownloadController, DownloadMetricsTracker, DownloadStats
from engine_manager import Aria2Engine
from hydownload.performance import policy
from hydownload.performance.policy import BACKGROUND, MAXIMUM, SMART, Balance, Parallelism


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for key in list(os.environ):
        if key.lower().endswith("_proxy"):
            monkeypatch.delenv(key)
    monkeypatch.setattr(policy, "_network_route", lambda: "local")


@pytest.fixture
def controller():
    return DownloadController(SimpleNamespace(client=Mock()))


def snapshot(**changes):
    base = DownloadStats("abc", "file", "active", 64 * 1024**2, 1000, 500, 0,
                         0, None, 4, 0, 0)
    return replace(base, **changes)


def test_default_engine_privacy_and_timeout(tmp_path, caplog):
    secret = "rpc-credential-sentinel"
    engine = Aria2Engine(aria2c_path=__file__, rpc_secret=secret, download_dir=tmp_path)
    args = engine._build_command()
    assert {"--no-conf=true", "--no-netrc=true", "--rpc-save-upload-metadata=false",
            "--seed-time=0", "--bt-save-metadata=false", "--rpc-listen-all=false"} <= set(args)
    assert not any(arg.startswith(("--save-session", "--input-file", "--bt-tracker="))
                   for arg in args)
    with patch("engine_manager.subprocess.Popen") as popen, \
         patch.object(engine, "_wait_for_rpc", return_value=False), \
         caplog.at_level(logging.INFO):
        popen.return_value.poll.return_value = None
        ok, failure = engine._launch_and_wait()
        assert not ok
        assert secret not in caplog.text + failure
        assert popen.call_args.kwargs["stderr"] == subprocess.DEVNULL
        popen.return_value.kill.assert_called_once()
        popen.return_value.stderr.read.assert_not_called()


@pytest.mark.parametrize("status", ["active", "error", "paused", "removed", "waiting"])
def test_full_length_is_not_completion(controller, tmp_path, status):
    path = tmp_path / "archive"
    control = tmp_path / "archive.aria2"
    control.write_bytes(b"resume")
    dl = SimpleNamespace(gid="g", total_length=40, completed_length=40, download_speed=0,
                         upload_speed=0, connections=1, files=[SimpleNamespace(path=path)],
                         name="archive", status=status, error_code="32",
                         error_message="https://example.test/?token=SECRET", pause=Mock())
    stats = controller._make_stats(dl)
    assert not stats.is_complete and not stats.is_torrent
    assert stats.files == [str(path)] and "SECRET" not in stats.error_message
    assert control.read_bytes() == b"resume"
    dl.is_torrent = dl.seeder = True
    torrent = controller._make_stats(dl)
    assert torrent.seeding == (status == "active")
    assert torrent.is_complete == (status == "active")
    dl.pause.assert_not_called()
    controller._api.get_download.return_value = dl
    controller._api.remove.return_value = [True]
    assert controller.cancel(dl.gid)
    controller._api.remove.assert_called_once_with([dl], force=True, files=False, clean=False)


def test_metrics_pauses_restarts_and_private_atomic_storage(tmp_path, monkeypatch):
    clock = [10]
    monkeypatch.setattr("hydownload.performance.cache.time.monotonic", lambda: clock[0])
    path = tmp_path / "metrics.json"
    path.write_text('{"legacy-secret": {"updated_at":"broken"}}')
    tracker = DownloadMetricsTracker(path)
    key = Path("private-file")
    tracker.update(key, 500, 100, 1000, False, False)
    clock[0] += 1
    tracker.update(key, 0, 300, 1000, False, False, active=False)
    clock[0] += 70
    tracker.update(key, 400, 300, 1000, False, False)
    clock[0] += 1
    tracker.update(key, 300, 500, 1000, False, False)
    tracker.close()
    clock[0] += 300
    tracker = DownloadMetricsTracker(path)
    tracker.update(key, 200, 500, 1000, False, False)
    clock[0] += 2
    assert tracker.update(key, 0, 1000, 1000, False, True) == (4, 225, 500)
    saved = path.read_text()
    assert "private-file" not in saved and "legacy-secret" not in saved
    assert json.loads(saved)
    if os.name != "nt":
        assert path.stat().st_mode & 0o077 == 0
    with patch("hydownload.performance.cache.os.replace", side_effect=OSError):
        tracker.update("another", 100, 100, 500, False, False)
        tracker.update("another", 100, 500, 500, False, True)
    assert path.read_text() == saved and list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("sockets,expected", [(1, 1), (4, 8)])
def test_learning_and_host_budget(sockets, expected):
    source = "https://private.example/path?token=abc"
    pool = Parallelism()
    job = pool.prepare(source, {}, SMART)
    pool.transfers["abc"] = job
    assert job.splits == 4
    for _ in range(5):
        pool.observe([snapshot(connections=sockets)], SMART)
    pool.observe([snapshot(status="complete")], SMART)
    pool.cache.save(force=True)
    assert "private" not in pool.cache.path.read_text()
    pool = Parallelism()
    pool.transfers["1"] = pool.prepare(source, {}, SMART)
    assert pool.transfers["1"].splits == expected
    for idx in range(2, 6):
        pool.transfers[str(idx)] = pool.prepare(source, {}, SMART)
    assert sum(job.splits for job in pool.transfers.values()) <= 16


def test_latency_signal_fallback_and_network_change(monkeypatch):
    clock = [10]
    monkeypatch.setattr(policy.time, "monotonic", lambda: clock[0])
    b = Balance()
    b.probe.poll = Mock(side_effect=[15, 120, None, None])
    b.configure(SMART, "https://latency.example:443")
    b.sample(1000, True, ("origin.example", 443))
    assert b.probe.poll.call_args.args[0] == ("latency.example", 443)
    clock[0] += 12
    b.sample(1000, True, None)
    assert b.limit == 700
    clock[0] += 25
    b.sample(900, True, None)
    assert b.latency is None and b.limit == 0  # Periodic capacity check.
    clock[0] += 3
    b.sample(1000, True, None)
    assert b.status == "Passive" and b.limit == 920
    monkeypatch.setattr(policy, "_network_route", lambda: "new interface")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example")
    clock[0] += 6
    b.sample(500, True, None)
    assert b.limit == 0 and b.peak == 500 and b.probe.poll.call_count == 4
    with pytest.raises(ValueError):
        b.configure(SMART, "https://user:password@private.example/path?token=abc")


def test_mode_changes_apply_real_limits_and_release(controller, monkeypatch):
    clock = [10]
    monkeypatch.setattr(policy.time, "monotonic", lambda: clock[0])
    stats = [snapshot()]
    totals = {"download_speed": 4096}
    controller.configure(BACKGROUND)
    controller.tick(stats, totals)
    clock[0] += 2
    controller.tick(stats, totals)
    change = controller._api.client.change_global_option
    assert 0 < totals["limit_bps"] < totals["download_speed"]
    change.assert_called_once_with({"max-overall-download-limit": str(totals["limit_bps"])})
    controller.configure(MAXIMUM)
    controller.tick(stats, totals)
    change.assert_called_with({"max-overall-download-limit": "0"})
    assert totals["limit_bps"] == 0 and totals["mode"] == MAXIMUM


def test_live_paused_rpc_and_selection(tmp_path):
    if not Aria2Engine._find_aria2c():
        pytest.skip("aria2c unavailable")
    with Aria2Engine(download_dir=tmp_path / "output", allow_loopback=True, extra_args=[
        "--enable-dht=false", "--enable-dht6=false", "--enable-peer-exchange=false",
    ]) as engine:
        ctrl = DownloadController(engine)
        gid = "0123456789abcdef"
        opts = {"gid": gid, "pause": "true", "out": "test.bin", "header": "Cookie: sid=test",
                "referer": "https://local.example/", "continue": "true"}
        http = ctrl.add("http://127.0.0.1:8080/test?token=secret", options=opts)
        assert http.gid == gid and http.name == "test.bin" and http.status == "paused"
        assert ctrl.cancel(gid)
        path = tmp_path / "sample.torrent"
        path.write_bytes(b"d4:infod5:filesld6:lengthi8e4:pathl5:a.txteed6:lengthi8e4:pathl5:b.txteee"
                         b"4:name4:test12:piece lengthi16384e6:pieces20:01234567890123456789ee")
        torrent = ctrl.add(path, options={"pause": "true"})
        assert ctrl.get_stats(torrent.gid).is_torrent
        assert ctrl.select_files(torrent.gid, [2])
        assert ctrl.get_stats(torrent.gid).selected_files == [2]
        with pytest.raises(ValueError):
            ctrl.select_files(torrent.gid, [0])
        assert not list(engine.download_dir.glob("*.torrent"))
        ctrl.close()


def test_retry_and_explicit_split_overrides():
    options = {"split": "16", "max-connection-per-server": "16", "max-tries": "1"}
    job = Parallelism().prepare("https://origin.example/path", options, MAXIMUM)
    assert job.splits == 16 and options["max-tries"] == "1"
    defaults = {}
    Parallelism().prepare("https://origin.example/path", defaults, SMART)
    assert 0 < int(defaults["max-tries"]) <= 5 and int(defaults["retry-wait"]) > 0


def test_sustained_contention_and_recovery(monkeypatch):
    clock = [0.]
    monkeypatch.setattr(policy.time, "monotonic", lambda: clock[0])
    balance = Balance()

    def simulate(capacity, seconds):
        for _ in range(seconds):
            balance.sample(min(capacity, balance.limit or capacity), True, None)
            clock[0] += 1
        return balance.limit

    assert simulate(10000, 6) == 9200
    assert simulate(4000, 14) == 3680
    assert simulate(10000, 24) == 9200
    balance.sample(0, False, None)
    assert balance.limit == 0 and balance.peak == 0


def test_credentials_never_follow_other_origins(tmp_path, local_origin, aria2_executable):
    from time import monotonic, sleep

    from benchmarks.local_origin import OFFLINE_ARIA2_ARGS, LocalOrigin, Route

    headers = (("Cookie", "session=fake"), ("Referer", "https://origin.example/"))
    with LocalOrigin() as other, Aria2Engine(
        tmp_path, aria2c_path=aria2_executable, allow_loopback=True, extra_args=list(OFFLINE_ARIA2_ARGS)
    ) as engine:
        local_origin.routes["/private"] = Route(b"data", required_headers=headers)
        local_origin.routes["/allowed"] = Route(b"", status=302, redirect_to="/private")
        local_origin.routes["/blocked"] = Route(b"", status=302, redirect_to=other.url("/leak"))
        other.routes["/leak"] = Route(b"must not be contacted")
        ctrl = DownloadController(engine)
        try:
            for name, expected in (("allowed", "complete"), ("blocked", "error")):
                handle = ctrl.add(local_origin.url("/" + name), options={
                    "header": "Cookie: session=fake", "referer": "https://origin.example/",
                    "max-tries": "1",
                })
                deadline = monotonic() + 5
                while monotonic() < deadline:
                    st = ctrl.get_stats(handle.gid)
                    if st.is_complete or st.is_error:
                        break
                    sleep(.05)
                assert st.status == expected
                ctrl.tick([st], ctrl.get_global_stats())
                assert not ctrl._relay.server.resources
            assert not other.snapshot()["requests"]
            assert (tmp_path / "allowed").read_bytes() == b"data"
            worker = ctrl._relay.worker
        finally:
            ctrl.close()
        assert not worker.is_alive()


def test_seeding_requires_opt_in_and_can_be_disabled(controller):
    item = SimpleNamespace(gid="torrent")
    controller._api.add_magnet.return_value = item
    controller.add("magnet:?xt=urn:btih:1234567890123456789012345678901234567890")
    assert controller._api.add_magnet.call_args.kwargs["options"]["seed-time"] == "0"
    torrent = snapshot(gid="torrent", is_torrent=True)
    controller.configure(SMART, seed=True)
    controller.tick([torrent], {})
    change = controller._api.client.change_option
    change.assert_called_once_with("torrent", {"seed-time": "720", "seed-ratio": "1.0"})
    controller.configure(SMART, seed=False)
    controller.tick([replace(torrent, seeding=True)], {})
    change.assert_called_with("torrent", {"seed-time": "0", "seed-ratio": "1.0"})
