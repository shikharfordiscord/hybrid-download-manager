"""Keep app state and network fixtures separate from the developer's machine."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session):
    # Several app modules compute paths at import time, before fixtures run.
    state = session.config._tmp_path_factory.mktemp("hydownload-home")
    environment = pytest.MonkeyPatch()
    for home_variable in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "APPDATA", "LOCALAPPDATA"):
        environment.setenv(home_variable, str(state))
    for key in os.environ.copy():
        if key.lower().endswith("_proxy"):
            environment.delenv(key, raising=False)
    if "QT_QPA_PLATFORM" not in os.environ:
        environment.setenv("QT_QPA_PLATFORM", "offscreen")
    session.config.hydownload_test_environment = environment


def pytest_sessionfinish(session):
    session.config.hydownload_test_environment.undo()


@pytest.fixture
def aria2_executable():
    executable = shutil.which("aria2c")
    if not executable:
        pytest.skip("aria2c is required for real-engine integration tests")
    return executable


@pytest.fixture
def local_origin():
    from benchmarks.local_origin import LocalOrigin

    with LocalOrigin() as origin:
        yield origin
