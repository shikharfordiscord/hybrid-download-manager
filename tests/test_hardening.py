"""Offline policy and protocol checks. Uses only disposable test data."""
import base64
import hashlib
import hmac
import json
import os
from http.client import HTTPConnection
from pathlib import Path

import pytest

from app_state import protect_legacy_files
from browser_interceptor import EXTENSION_ORIGIN, BrowserInterceptorServer
from hydownload.downloads.metadata import check_tree, checked_bytes, decode, encode
from hydownload.guard import MAX_META, allowed_ip, filename, target, web_url


def test_manifest_identity_and_session():
    manifest = json.loads(Path("extension/manifest.json").read_text())
    digest = hashlib.sha256(base64.b64decode(manifest["key"])).hexdigest()
    extension = "".join(chr(97 + int(char, 16)) for char in digest[:32])
    assert EXTENSION_ORIGIN == "chrome-extension://" + extension
    srv = BrowserInterceptorServer(port=0)
    sessions = set()
    for _ in range(2):
        srv.start()
        try:
            def fetch(path, headers):
                conn = HTTPConnection("127.0.0.1", srv.bound_port, timeout=2)
                try:
                    conn.request("GET", path, headers=headers)
                    response = conn.getresponse()
                    return response.status, json.load(response)
                finally:
                    conn.close()

            def mac(message):
                return hmac.digest(srv.pairing_token.encode(), message.encode(), "sha256").hex()

            nonce = "a" * 32
            path = "/proof/" + nonce
            assert fetch("/status", {})[0] == 401
            assert fetch(path, {})[0] == 401
            assert fetch(path, {"Origin": "chrome-extension://" + "a"*32})[0] == 403
            status, reply = fetch(path, {"Origin": EXTENSION_ORIGIN, "X-HyDownload-Proof": mac("client:" + nonce)})
            assert status == 200
            session = reply["session"]
            assert reply["proof"] == mac(f"server:{nonce}:{session}")
            for old in sessions:
                assert fetch("/status", {"X-HyDownload-Token": old})[0] == 401
            token = mac("session:" + session)
            assert fetch("/status", {"X-HyDownload-Token": token})[0] == 200
            sessions.add(token)
        finally:
            srv.stop()
    assert len(sessions) == 2


@pytest.mark.parametrize("ip", ["127.0.0.1", "::1", "::ffff:127.0.0.1", "169.254.169.254",
                                "10.0.0.1", "192.168.1.1", "172.16.0.1", "fe80::1", "fc00::1"])
def test_destinations(ip):
    assert not allowed_ip(ip)
    with pytest.raises(ValueError):
        web_url("https://" + (f"[{ip}]" if ":" in ip else ip))


@pytest.mark.parametrize("name", ["CON", "COM1.txt", "aux", ".", "..", "-file", "a/b", "a\\b", "a:b", "a\0b"])
def test_component_policy(tmp_path, name):
    assert filename(name) != name
    assert target(tmp_path, name).parent == tmp_path
    info = {b"name": b"folder", b"files": [{b"path": [name.encode()], b"length": 1}],
            b"pieces": b"0" * 20, b"piece length": 16384}
    with pytest.raises(ValueError, match="path"):
        check_tree(info, tmp_path)


def test_fresh_collision_and_private_permissions(tmp_path):
    original = tmp_path / "report.pdf"
    original.write_bytes(b"original")
    assert target(tmp_path, original.name).name == "report (1).pdf"
    assert original.read_bytes() == b"original"
    if os.name != "nt":
        (tmp_path / "shortcut").symlink_to(original)
        with pytest.raises(ValueError):
            target(tmp_path, "shortcut")
        old = tmp_path / "hydownload.session"
        old.write_bytes(b"old")
        old.chmod(0o644)
        protect_legacy_files(tmp_path)
        assert old.stat().st_mode & 0o777 == 0o600


def test_metadata_limits(tmp_path):
    info = {b"name": b"test", b"length": 1, b"piece length": 16384, b"pieces": b"0"*20}
    data = encode({b"info": info})
    assert decode(data)[b"info"] == info
    with pytest.raises(ValueError):
        decode(b"l"*34 + b"e"*34)
    path = tmp_path / "metadata.torrent"
    with path.open("wb") as f:
        f.truncate(MAX_META+1)
    with pytest.raises(ValueError, match="oversized"):
        checked_bytes(path, tmp_path, None)
