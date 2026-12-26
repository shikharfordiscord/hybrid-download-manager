"""Smoke-test transfer interactions without constructing a real backend."""

from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep

import pytest
from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QInputDialog

import main_ui
from download_controller import DownloadStats
from hydownload.ui.instance import SingleInstance
from repack_manager import RepackGroup, RepackPart, RepackStatus
from ui_components import FileSelectionDialog, SettingsDialog


class FakeBackend(QObject):
    updated = pyqtSignal(list, dict, list)
    error = pyqtSignal(str)
    notice = pyqtSignal(str, str)
    ready = pyqtSignal(int, bool)
    finished = pyqtSignal()

    def __init__(self, download_dir, token, parent):
        super().__init__(parent)
        self.commands = []

    def start(self):
        self.ready.emit(6235, True)

    def submit(self, *args):
        self.commands.append(args)

    def isRunning(self):
        return False


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or main_ui.HyDownloadApplication([])
    return instance


@pytest.fixture
def window(app, monkeypatch, tmp_path):
    monkeypatch.setattr(main_ui, "load_preferences", lambda: {"clipboard": False, "sleep": False})
    monkeypatch.setattr(main_ui, "load_last_download_dir", lambda: tmp_path)
    monkeypatch.setattr(main_ui, "save_preferences", lambda prefs: None)
    monkeypatch.setattr(main_ui, "get_or_create_pairing_token", lambda: "fake-token-for-ui-tests")
    instance = main_ui.MainWindow("monospace", backend_factory=FakeBackend)
    instance.show()
    app.processEvents()
    yield instance
    instance.close()
    instance.deleteLater()
    app.processEvents()


def make_stats(gid, filename, status):
    return DownloadStats(
        gid=gid, name=filename, status=status, total_bytes=100, completed_bytes=44,
        download_speed=10, upload_speed=0, progress=44.0, eta_seconds=6,
        connections=2, num_seeders=0, num_peers=0,
    )


def test_snapshot_navigation_search_and_keyboard_actions(window):
    window.backend.updated.emit([
        make_stats("1", "field-recording.wav", "paused"),
        make_stats("2", "colour-references.zip", "active"),
    ], {"num_active": 1, "activity": ["Transfer queued"]}, [])
    assert window.tree.topLevelItemCount() == 2
    assert window.inspector_toggle.isChecked()
    assert window.tree.columnCount() == 5
    window.inspector_toggle.click()
    window.search.setText("FIELD")
    assert window.tree.topLevelItemCount() == 1
    window.tree.setCurrentItem(window.tree.topLevelItem(0))
    QTest.keyClick(window.tree, Qt.Key.Key_Space)
    assert window.backend.commands[-1] == ("resume", [("download", "1")])
    QTest.keyClick(window.tree, Qt.Key.Key_Return)
    assert window.inspector_tabs.isVisible()
    assert [window.inspector_tabs.tabText(i) for i in range(5)] == [
        "Overview", "Performance", "Connections", "Files", "Activity"
    ]
    QTest.mouseClick(window._nav_buttons["downloading"], Qt.MouseButton.LeftButton)
    assert window.tree.topLevelItemCount() == 0
    window.search.clear()
    assert window.tree.topLevelItem(0).text(0) == "colour-references.zip"
    window.profile.setCurrentText("Background")
    assert window.backend.commands[-1][0::2] == ("configure", "Background", False)


def test_buffer_external_launch_during_reconnect(window):
    window.backend.ready.emit(0, True)
    assert window.engine_status.text() == "Reconnecting engine"
    window.accept_external_uris(["magnet:?xt=urn:btih:demo", "magnet:?xt=urn:btih:demo"])
    assert [item for item in window.backend.commands if item[0] == "add"] == []
    window.backend.ready.emit(6235, True)
    assert [item[1] for item in window.backend.commands if item[0] == "add"] == ["magnet:?xt=urn:btih:demo"]


def test_archive_part_refresh_routes_to_the_group(window, monkeypatch):
    part = RepackPart("", "sample.7z.001", 1)
    group = RepackGroup("archive1", "Sample Archive", parts=[part], status=RepackStatus.ERROR)
    window.backend.updated.emit([], {}, [group])
    child = window.tree.topLevelItem(0).child(0)
    window.tree.setCurrentItem(child)
    monkeypatch.setattr(QInputDialog, "getText", lambda *args: ("https://example.test/sample.7z.001", True))
    window._on_refresh_url()
    assert window.backend.commands[-1] == ("refresh_part", "archive1", part.filename, "https://example.test/sample.7z.001")


def test_torrent_file_selector_preserves_one_based_selection(app):
    dialog = FileSelectionDialog(None, ["info.txt", "video.mkv", "subtitles.srt"], [2])
    assert dialog.selected_indices() == [2]
    dialog.files.item(2).setCheckState(Qt.CheckState.Checked)
    assert dialog.selected_indices() == [2, 3]
    dialog._set_checked(Qt.CheckState.Unchecked)
    assert not dialog.save_button.isEnabled()


def test_optional_latency_endpoint_requires_an_https_origin(app, tmp_path):
    dialog = SettingsDialog(None, tmp_path, False, False, "fake-token", "", False, "")
    assert not dialog.endpoint_field.isEnabled()
    dialog.chk_endpoint.setChecked(True)
    for invalid in ("http://example.org", "https://example.org/probe", "https://user@example.org"):
        dialog.endpoint_field.setText(invalid)
        dialog._validate()
        assert dialog.result() == 0
    dialog.endpoint_field.setText("https://example.org:8443")
    dialog._validate()
    assert dialog.result() == 1


def test_second_instance_forwards_one_batch(app, tmp_path):
    owner = SingleInstance(tmp_path)
    secondary = SingleInstance(tmp_path)
    assert owner.start_owner()
    assert not secondary.start_owner()
    captured = []
    owner.open_requested.connect(captured.append)
    uris = ["magnet:?xt=urn:btih:alpha", "magnet:?xt=urn:btih:beta"]
    try:
        with ThreadPoolExecutor() as executor:
            forwarded = executor.submit(secondary.forward, uris)
            deadline = monotonic() + 4
            while not forwarded.done() and monotonic() < deadline:
                app.processEvents()
                sleep(.01)
            assert forwarded.result(timeout=0) is True
        assert captured == [uris]
    finally:
        owner.close()


@pytest.mark.parametrize("click", ["Trigger", "Context", "DoubleClick"])
def test_mac_tray_menu_is_deferred_and_does_not_quit(app, monkeypatch, request, click):
    monkeypatch.setattr(main_ui.sys, "platform", "darwin")
    window = request.getfixturevalue("window")
    assert window.tray.contextMenu() is None
    window.backend.commands.clear()
    reason = getattr(main_ui.QSystemTrayIcon.ActivationReason, click)
    window.tray.activated.emit(reason)
    assert not window.tray_menu.isVisible()
    app.processEvents()
    assert window.tray_menu.isVisible()
    assert window.isVisible() and not window._closing
    assert not window.backend.commands
    window.tray_menu.hide()
    window.tray_menu.actions()[1].trigger()
    assert window.backend.commands == [("pause_all",)]
    window.tray.activated.emit(reason)
    window.close()
    app.processEvents()
    assert not window.tray_menu.isVisible()


def test_profile_popup_fits_all_modes(app, request):
    previous = app.styleSheet()
    picker = None
    try:
        app.setStyleSheet(main_ui.get_resource_path("styles.qss").read_text(encoding="utf8"))
        picker = request.getfixturevalue("window").profile
        app.processEvents()
        for row, name in enumerate(main_ui.PROFILES):
            picker.showPopup()
            app.processEvents()
            view = picker.view()
            assert view.isVisible()
            assert view.window().y() >= picker.mapToGlobal(picker.rect().bottomLeft()).y() - 1
            assert view.viewport().width() >= view.sizeHintForColumn(0)
            for i in range(picker.count()):
                assert view.viewport().rect().contains(view.visualRect(picker.model().index(i, 0)))
            rect = view.visualRect(picker.model().index(row, 0))
            QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())
            assert picker.currentText() == name
    finally:
        if picker is not None:
            picker.hidePopup()
        app.setStyleSheet(previous)
