"""
tests/test_core.py — Unit tests for HyDownload Manager
======================================================
Covers:
  1. Filename parsing, .rar vs .r00 ordering, mixed-paste clustering
  2. Authenticated /add HTTP server (Host, Origin, Token, URL schemes, sync ack)
  3. Archive completion state, aria2 reported file path, & verification status text
  4. Clipboard URL query-string parsing
  5. Safe AppleScript notification arguments & sleep guard flags
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app_state import is_clipboard_download_url
from browser_bridge import BrowserDownloadBridge
from browser_interceptor import BrowserInterceptorServer
from clipboard_monitor import ClipboardMonitor
from engine_manager import Aria2Engine
from platform_service import (
    SleepPreventer,
    register_default_handlers,
    register_magnet_handler,
    register_torrent_file_association,
    send_notification,
)
from queue_manager import QueueCoordinator, partition_pasted_links
from repack_manager import RepackManager, RepackStatus, parse_multipart_name


class TestFilenameAndArchiveParsing(unittest.TestCase):
    def test_parse_multipart_variants(self):
        self.assertEqual(parse_multipart_name("dataset.part01.rar"), ("dataset", 1, "rar"))
        self.assertEqual(parse_multipart_name("dataset.part12.rar"), ("dataset", 12, "rar"))
        self.assertEqual(parse_multipart_name("backup.7z.003"), ("backup", 3, "003"))
        self.assertEqual(parse_multipart_name("movie.r00"), ("movie", 0, "r00"))

    def test_mixed_paste_keeps_single_links_out_of_archives(self):
        mgr = RepackManager(download_controller=None)
        blob = (
            "https://cdn.example.com/pack.part01.rar\n"
            "https://cdn.example.com/pack.part02.rar\n"
            "https://example.com/unrelated.iso\n"
            "magnet:?xt=urn:btih:abcdef123456\n"
        )
        archives, singles = partition_pasted_links(blob, mgr)
        self.assertEqual(len(archives), 1)
        self.assertEqual(len(next(iter(archives.values()))), 2)
        self.assertEqual(len(singles), 2)

    def test_old_rar_prefers_rar_over_r00(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "archive.r00").write_bytes(b"r00")
            (d / "archive.r01").write_bytes(b"r01")
            (d / "archive.rar").write_bytes(b"rar")

            mgr = RepackManager(download_controller=None, default_dir=d)
            grp = mgr.create_group(
                "Archive",
                [
                    {"url": "http://x/archive.r00", "filename": "archive.r00", "part": 0},
                    {"url": "http://x/archive.r01", "filename": "archive.r01", "part": 1},
                    {"url": "http://x/archive.rar", "filename": "archive.rar", "part": 1},
                ],
                download_dir=d,
                auto_extract=False,
            )
            first = mgr._find_first_part(grp)
            self.assertIsNotNone(first)
            self.assertEqual(first.name, "archive.rar")

    def test_media_files_stay_separate_from_split_archives(self):
        mgr = RepackManager(download_controller=None)
        blob = (
            "https://cdn.example.com/Movie_Part1.mkv\n"
            "https://cdn.example.com/Movie.part02.rar\n"
            "https://cdn.example.com/Movie.part03.rar\n"
            "https://cdn.example.com/Movie.part01.zip\n"
        )
        clusters = mgr.parse_links_blob(blob)
        all_filenames = {k: [i["filename"] for i in v] for k, v in clusters.items()}
        # Movie_Part1.mkv must never be merged into the Movie RAR cluster
        rar_cluster = next(v for v in all_filenames.values() if "Movie.part02.rar" in v)
        self.assertEqual(rar_cluster, ["Movie.part02.rar", "Movie.part03.rar"])
        self.assertNotIn("Movie_Part1.mkv", rar_cluster)
        self.assertNotIn("Movie.part01.zip", rar_cluster)

    def test_create_group_generates_unique_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = RepackManager(download_controller=None, default_dir=tmp)
            items = [{"url": "http://x/a.part01.rar", "filename": "a.part01.rar", "part": 1}]
            g1 = mgr.create_group("SameTitle", items, download_dir=Path(tmp) / "out", auto_extract=False)
            g2 = mgr.create_group("SameTitle", items, download_dir=Path(tmp) / "out", auto_extract=False)
            self.assertNotEqual(g1.group_id, g2.group_id)
            self.assertEqual(len(mgr.groups), 2)


class TestArchiveCompletionAndVerification(unittest.TestCase):
    def test_uses_aria2_reported_path_and_not_verified_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            actual_file = d / "renamed_by_server.rar"
            actual_file.write_bytes(b"hello")

            fake_stats = SimpleNamespace(
                is_complete=True,
                is_error=False,
                error_message="",
                files=[str(actual_file)],
            )
            fake_ctrl = SimpleNamespace(
                add=lambda url, download_dir=None: SimpleNamespace(gid="g1"),
                get_stats=lambda gid: fake_stats,
            )

            mgr = RepackManager(fake_ctrl, default_dir=d)
            grp = mgr.create_group(
                "TestSet",
                [{"url": "http://x/download?id=1", "filename": "download", "part": 1}],
                download_dir=d,
                auto_extract=False,
                auto_verify=True,
            )
            mgr.start_group(grp.group_id)

            # Avoid spawning background thread race during synchronous assertion
            with patch.object(mgr, "_on_all_parts_downloaded") as mock_done:
                mgr.update_status()
                mock_done.assert_called_once_with(grp)

            self.assertEqual(grp.parts[0].file_path, actual_file)

            # Run worker synchronously to verify honest status text when no checksum file exists
            grp.status = RepackStatus.DOWNLOADING
            mgr._post_process_worker(grp)
            self.assertEqual(grp.status, RepackStatus.COMPLETED)
            self.assertEqual(grp.status_message, "Completed (not verified)")

    def test_checksum_verified_message_when_sha256_matches(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            f = d / "part1.bin"
            data = b"verified payload"
            f.write_bytes(data)
            digest = hashlib.sha256(data).hexdigest()
            (d / "checksums.sha256").write_text(f"{digest}  part1.bin\n", encoding="utf-8")

            mgr = RepackManager(download_controller=None, default_dir=d)
            grp = mgr.create_group(
                "VerifiedSet",
                [{"url": "http://x/part1.bin", "filename": "part1.bin", "part": 1}],
                download_dir=d,
                auto_extract=False,
                auto_verify=True,
            )
            grp.status = RepackStatus.DOWNLOADING
            mgr._post_process_worker(grp)
            self.assertEqual(grp.status, RepackStatus.COMPLETED)
            self.assertEqual(grp.status_message, "Completed (checksum verified)")

    def test_rebind_restored_downloads_matches_by_path_and_clears_stale_gid(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            part1_path = (d / "set.part01.rar").resolve()
            dispatched = []

            fake_ctrl = SimpleNamespace(
                add=lambda url, download_dir=None: (dispatched.append(url), SimpleNamespace(gid="fresh_p2"))[1],
                get_stats=lambda gid: None,
            )
            mgr = RepackManager(fake_ctrl, default_dir=d)
            mgr.load_serialized([{
                "group_id": "grp123",
                "title": "TestSet",
                "download_dir": str(d),
                "extract_dir": None,
                "status": "DOWNLOADING",
                "status_message": "Downloading Part 1 of 2",
                "auto_extract": False,
                "auto_verify": False,
                "sequential": True,
                "parts": [
                    {
                        "url": "http://x/set.part01.rar",
                        "filename": "set.part01.rar",
                        "part_num": 1,
                        "gid": "stale_gid_1",
                        "completed": False,
                        "file_path": str(part1_path),
                    },
                    {
                        "url": "http://x/set.part02.rar",
                        "filename": "set.part02.rar",
                        "part_num": 2,
                        "gid": "stale_gid_2",
                        "completed": False,
                        "file_path": None,
                    },
                ],
            }])

            restored_stats = [
                SimpleNamespace(
                    gid="new_gid_1",
                    is_complete=True,
                    files=[str(part1_path)],
                ),
            ]
            mgr.rebind_restored_downloads(restored_stats)

            grp = mgr.groups["grp123"]
            self.assertTrue(grp.parts[0].completed)
            self.assertEqual(grp.parts[0].gid, "new_gid_1")
            self.assertEqual(grp.parts[0].file_path, part1_path)
            # Stale gid_2 was unmatched -> cleared and immediately re-dispatched for sequential next part
            self.assertEqual(dispatched, ["http://x/set.part02.rar"])
            self.assertEqual(grp.parts[1].gid, "fresh_p2")


class TestEngineSessionRecoveryAndFlags(unittest.TestCase):
    def test_start_recovers_from_corrupted_session_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            sess = Path(tmp) / "hydownload.session"
            sess.write_text("CORRUPT_SESSION_DATA", encoding="utf-8")

            with patch.object(Aria2Engine, "_find_aria2c", return_value="/usr/bin/aria2c"):
                engine = Aria2Engine(download_dir=tmp, session_file=sess)

            # Verify --seed-time=0 is not emitted while --seed-ratio=1.0 is preserved
            cmd_with_session = engine._build_command()
            self.assertNotIn("--seed-time=0", cmd_with_session)
            self.assertIn("--seed-ratio=1.0", cmd_with_session)
            self.assertIn(f"--input-file={sess.resolve()}", cmd_with_session)

            seen_cmds = []

            def fake_launch():
                c = engine._build_command()
                seen_cmds.append(c)
                if len(seen_cmds) == 1:
                    return False, "session parse failed"
                return True, ""

            with patch.object(engine, "_launch_and_wait", side_effect=fake_launch), \
                 patch("engine_manager.atexit.register"):
                engine.start()

            self.assertEqual(len(seen_cmds), 2)
            self.assertFalse(engine.session_file.exists())
            self.assertTrue(engine.session_file.with_suffix(".session.bak").is_file())
            self.assertFalse(any(a.startswith("--input-file=") for a in seen_cmds[1]))


class TestInterceptorServer(unittest.TestCase):
    def setUp(self):
        self.received = []
        self.accept_next = True

        def handler(data):
            self.received.append(data)
            if self.accept_next:
                return True, "queued"
            return False, "rejected"

        self.token = "test-pairing-token-123456"
        self.srv = BrowserInterceptorServer(port=0, on_download=handler, pairing_token=self.token).start()
        self.token = self.srv._server.session_token
        self.base = f"http://127.0.0.1:{self.srv.bound_port}"

    def tearDown(self):
        self.srv.stop()

    def _post(self, path: str, payload: dict, headers: dict):
        req = urllib.request.Request(
            f"{self.base}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", **headers},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8")), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8")), dict(e.headers)

    def test_rejects_missing_or_wrong_token(self):
        code, _, _ = self._post("/add", {"url": "https://example.com/a.zip"}, {})
        self.assertEqual(code, 401)
        code2, _, _ = self._post("/add", {"url": "https://example.com/a.zip"}, {"X-HyDownload-Token": "wrong"})
        self.assertEqual(code2, 401)

    def test_rejects_web_origin_and_drops_wildcard_cors(self):
        code, _, hdrs = self._post(
            "/add",
            {"url": "https://example.com/a.zip"},
            {"X-HyDownload-Token": self.token, "Origin": "https://evil.example.com"},
        )
        self.assertEqual(code, 403)
        self.assertNotEqual(hdrs.get("Access-Control-Allow-Origin"), "*")

    def test_accepts_extension_origin_with_valid_token_and_scheme(self):
        ext_origin = "chrome-extension://pollnpejdakndicocekdpojibomkkllg"
        code, body, hdrs = self._post(
            "/add",
            {"url": "magnet:?xt=urn:btih:12345"},
            {"X-HyDownload-Token": self.token, "Origin": ext_origin},
        )
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "queued")
        self.assertEqual(hdrs.get("Access-Control-Allow-Origin"), ext_origin)
        self.assertEqual(len(self.received), 1)

    def test_rejects_disallowed_scheme(self):
        code, _, _ = self._post(
            "/add",
            {"url": "file:///etc/passwd"},
            {"X-HyDownload-Token": self.token},
        )
        self.assertEqual(code, 400)

    def test_returns_422_when_handler_rejects(self):
        self.accept_next = False
        code, _, _ = self._post(
            "/add",
            {"url": "https://example.com/a.zip"},
            {"X-HyDownload-Token": self.token},
        )
        self.assertEqual(code, 422)

    def test_browser_bridge_sanitizes_headers_and_emits_signals(self):
        import threading
        captured_calls = []

        def fake_add(url, download_dir=None, options=None):
            captured_calls.append((url, download_dir, options))
            if "fail" in url:
                raise RuntimeError("bad url")
            return SimpleNamespace(gid="g99", name="test.zip")

        fake_ctrl = SimpleNamespace(add=fake_add)
        bridge = BrowserDownloadBridge(
            controller=fake_ctrl,
            get_download_dir=lambda: Path("/tmp"),
            pairing_token="tok1234567890123456",
            port=0,
        )
        accepted = []
        rejected = []
        bridge.download_accepted.connect(lambda g, u, n: accepted.append((g, u, n)))
        bridge.download_rejected.connect(lambda u, e: rejected.append((u, e)))

        ack = threading.Event()
        res = {}
        bridge._handle_on_main_thread(
            {
                "url": "https://example.com/file.zip",
                "filename": "file.zip",
                "cookies": "sid=abc\r\nX-Injected: evil",
                "referrer": "https://ref.example.com/\r\nBad: 1",
            },
            ack,
            res,
        )
        self.assertTrue(ack.is_set())
        self.assertTrue(res["ok"])
        self.assertEqual(accepted, [("g99", "https://example.com/file.zip", "file.zip")])
        opts = captured_calls[0][2]
        self.assertNotIn("\r", opts["header"])
        self.assertNotIn("\n", opts["header"])
        self.assertNotIn("\r", opts["referer"])
        self.assertNotIn("\n", opts["referer"])

        ack2 = threading.Event()
        res2 = {}
        bridge._handle_on_main_thread({"url": "https://example.com/fail.zip"}, ack2, res2)
        self.assertTrue(ack2.is_set())
        self.assertFalse(res2["ok"])
        self.assertEqual(rejected, [("https://example.com/fail.zip", "bad url")])


class TestClipboardAndPlatform(unittest.TestCase):
    def test_clipboard_detects_query_string_urls(self):
        self.assertTrue(is_clipboard_download_url("https://cdn.example.com/file.zip?token=abc&dl=1"))
        self.assertTrue(is_clipboard_download_url("magnet:?xt=urn:btih:abcdef"))
        self.assertFalse(is_clipboard_download_url("https://example.com/page.html?ref=home"))

    def test_applescript_passes_args_not_interpolated(self):
        with patch("platform_service.IS_MACOS", True), patch("platform_service.subprocess.Popen") as mock_popen:
            evil_name = 'movie"; do shell script "whoami"; "'
            send_notification("Done", evil_name, "App")
            args = mock_popen.call_args[0][0]
            self.assertEqual(args[0], "osascript")
            self.assertEqual(args[1], "-e")
            self.assertNotIn(evil_name, args[2])
            self.assertIn(evil_name, args[3:])

    def test_sleep_preventer_uses_pid_watch_and_no_display_flag(self):
        with patch("platform_service.IS_MACOS", True), patch("platform_service.IS_WINDOWS", False), \
             patch("platform_service.subprocess.Popen") as mock_popen:
            mock_popen.return_value = SimpleNamespace(pid=999, poll=lambda: None, terminate=lambda: None, wait=lambda timeout=1: None)
            sp = SleepPreventer()
            sp.start()
            cmd = mock_popen.call_args[0][0]
            self.assertIn("-w", cmd)
            self.assertNotIn("-d", cmd)
            self.assertNotIn("-u", cmd)

    def test_windows_registers_magnet_and_torrent_associations(self):
        created_keys: dict[tuple[object, str], dict[str, str]] = {}

        class FakeKey:
            def __init__(self, root, subkey):
                self.id = (root, subkey)
                created_keys.setdefault(self.id, {})

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        fake_winreg = SimpleNamespace(
            HKEY_CURRENT_USER="HKCU",
            REG_SZ=1,
            CreateKey=lambda root, subkey: FakeKey(root, subkey),
            SetValueEx=lambda key, name, reserved, typ, val: created_keys[key.id].__setitem__(name, val),
        )

        with patch("platform_service.IS_MACOS", False), \
             patch("platform_service.IS_WINDOWS", True), \
             patch.dict(sys.modules, {"winreg": fake_winreg}), \
             patch("platform_service.sys.executable", r"C:\Apps\hydownload managers.exe"), \
             patch("platform_service.sys.frozen", True, create=True):
            ok_mag, msg_mag = register_magnet_handler()
            ok_tor, msg_tor = register_torrent_file_association()

        self.assertTrue(ok_mag, msg_mag)
        self.assertTrue(ok_tor, msg_tor)
        expected_cmd = r'"C:\Apps\hydownload managers.exe" "%1"'
        self.assertEqual(created_keys[("HKCU", r"Software\Classes\.torrent")][""], "HyDownloadManager.Torrent")
        self.assertEqual(
            created_keys[("HKCU", r"Software\Classes\HyDownloadManager.Torrent\shell\open\command")][""],
            expected_cmd,
        )
        self.assertEqual(
            created_keys[("HKCU", r"Software\Classes\magnet\shell\open\command")][""],
            expected_cmd,
        )

    def test_windows_handler_partial_failure_reports_independently(self):
        class OkKey:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_create_key(root, subkey):
            if ".torrent" in subkey or "Torrent" in subkey:
                raise PermissionError("access denied")
            return OkKey()

        fake_winreg = SimpleNamespace(
            HKEY_CURRENT_USER="HKCU",
            REG_SZ=1,
            CreateKey=fake_create_key,
            SetValueEx=lambda *a: None,
        )
        with patch("platform_service.IS_MACOS", False), \
             patch("platform_service.IS_WINDOWS", True), \
             patch.dict(sys.modules, {"winreg": fake_winreg}):
            ok_all, combined = register_default_handlers()

        self.assertFalse(ok_all)
        self.assertIn("magnet: URL scheme registered on Windows.", combined)
        self.assertIn(".torrent file association failed", combined)

    def test_clipboard_monitor_dedups_and_respects_enabled(self):
        fake_cb = SimpleNamespace(text=lambda: "https://cdn.example.com/movie.zip?token=1")
        detected = []
        with patch("clipboard_monitor.QApplication.clipboard", return_value=fake_cb):
            mon = ClipboardMonitor(enabled=True)
            mon.link_detected.connect(detected.append)
            mon.check_now()
            mon.check_now()  # Duplicate text ignored
            self.assertEqual(detected, ["https://cdn.example.com/movie.zip?token=1"])

            mon.enabled = False
            fake_cb.text = lambda: "magnet:?xt=urn:btih:999"
            mon.check_now()
            self.assertEqual(len(detected), 1)

    def test_queue_coordinator_poll_refresh_and_inspector_state(self):
        from download_controller import DownloadStats

        mgr = RepackManager(download_controller=None)
        qc = QueueCoordinator(ctrl=SimpleNamespace(), repack_mgr=mgr)
        qc.gids_order = ["meta1"]

        meta_stat = DownloadStats(
            gid="meta1",
            name="Ubuntu.iso",
            status="fetching metadata",
            total_bytes=0,
            completed_bytes=0,
            download_speed=0,
            upload_speed=0,
            progress=0.0,
            eta_seconds=None,
            connections=0,
            num_seeders=0,
            num_peers=3,
            is_metadata=True,
            followed_by=["real1"],
        )
        real_stat = DownloadStats(
            gid="real1",
            name="Ubuntu.iso",
            status="complete",
            total_bytes=1024,
            completed_bytes=1024,
            download_speed=0,
            upload_speed=0,
            progress=100.0,
            eta_seconds=None,
            connections=4,
            num_seeders=2,
            num_peers=5,
            is_metadata=False,
            avg_speed=512,
            max_speed=1024,
            bitfield="ffff",
        )
        summary, _groups = qc.process_poll_update(
            [meta_stat, real_stat],
            {"download_speed": 0, "upload_speed": 0, "num_active": 0},
        )
        self.assertEqual(qc.gids_order, ["real1"])
        self.assertEqual(summary.category_counts["all"], 1)
        self.assertEqual(summary.category_counts["completed"], 1)
        self.assertEqual(len(summary.newly_completed), 1)
        self.assertEqual(summary.newly_completed[0].gid, "real1")

        info = qc.get_inspector_state([("download", "real1")])
        self.assertEqual(info["bitfield"], "ffff")
        self.assertTrue(info["is_complete"])
        self.assertIn("Average", info["stats_text"])


if __name__ == "__main__":
    unittest.main()
