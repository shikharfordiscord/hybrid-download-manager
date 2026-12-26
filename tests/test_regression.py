"""Regression checks for launch isolation and the UI's filesystem path contract."""

from __future__ import annotations

import json
from http.client import HTTPConnection
from pathlib import Path

from engine_manager import Aria2Engine


def test_engine_defaults_ignore_host_configuration(aria2_executable, tmp_path):
    engine = Aria2Engine(download_dir=tmp_path, aria2c_path=aria2_executable)
    command = engine._build_command()
    assert "--no-conf=true" in command
    assert "--no-netrc=true" in command
    assert "--rpc-listen-all=false" in command
    assert "--bt-save-metadata=false" in command
    assert "--rpc-save-upload-metadata=false" in command
    assert "--seed-time=0" in command
    assert not any(
        option.startswith(("--bt-tracker=", "--dht-entry-point", "--save-session", "--input-file="))
        for option in command
    )


def test_loopback_rpc_requires_authentication(aria2_executable, tmp_path, monkeypatch):
    from benchmarks.local_origin import OFFLINE_ARIA2_ARGS

    # A deliberately dead localhost proxy proves the app RPC bypasses inherited proxy settings.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    with Aria2Engine(tmp_path, aria2c_path=aria2_executable, extra_args=list(OFFLINE_ARIA2_ARGS)) as engine:
        rpc = HTTPConnection("127.0.0.1", engine.rpc_port, timeout=2)
        try:
            message = {"id": 1, "jsonrpc": "2.0", "method": "aria2.getVersion", "params": []}
            rpc.request("POST", "/jsonrpc", json.dumps(message))
            denied = json.loads(rpc.getresponse().read())
            assert "error" in denied
            assert "result" not in denied
        finally:
            rpc.close()
        assert engine.client.client.get_version()["version"]
        assert not (Path.home() / ".aria2" / "hydownload.session").exists()
