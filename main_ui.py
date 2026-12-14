"""
main_ui.py — HyDownload Manager Workstation Interface
======================================================
Cross-platform PyQt6 workstation GUI (macOS & Windows) wired to:
  - app_state.py (persisted settings, pairing token, session state, clipboard URL parser)
  - queue_manager.py (mixed-paste partitioning, category filtering, incremental tree sync)
  - ui_components.py (QSS theme widgets, bitfield chunk map, sparkline, dialogs)
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from PyQt6.QtCore import (
    QEvent,
    QSize,
    Qt,
    QThread,
    QTimer,
    pyqtSignal,
    pyqtSlot,
)
from PyQt6.QtGui import (
    QAction,
    QColor,
    QIcon,
    QKeySequence,
    QPainter,
    QPixmap,
)
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSplitter,
    QSystemTrayIcon,
    QTreeWidget,
    QVBoxLayout,
    QWidget,
)

from app_state import (
    APP_NAME,
    APP_VERSION,
    DISPLAY_TITLE,
    get_or_create_pairing_token,
    is_clipboard_download_url,
    load_last_download_dir,
    load_session_state,
    save_last_download_dir,
    save_session_state,
)
from browser_interceptor import BrowserInterceptorServer
from download_controller import DownloadController, DownloadStats
from engine_manager import Aria2Engine, Aria2EngineError
from platform_service import (
    IS_MACOS,
    IS_WINDOWS,
    SleepPreventer,
    get_app_style,
    get_resource_path,
    get_reveal_label,
    reveal_in_file_manager,
    send_notification,
)
from queue_manager import (
    COL_ETA,
    COL_NAME,
    COL_PROGRESS,
    COL_SIZE,
    COL_SPEED,
    partition_pasted_links,
    sync_transfer_tree,
)
from repack_manager import RepackManager, RepackStatus
from ui_components import (
    COLOR_BLUE,
    COLOR_TEXT,
    ROLE_ID,
    ROLE_KIND,
    AddDownloadDialog,
    ChunkMapWidget,
    DownloadDetailsDialog,
    SettingsDialog,
    SidebarNavButton,
    SparklineWidget,
    TransferItemDelegate,
    configure_fonts,
    make_mono_font,
    make_vector_icon,
)

logger = logging.getLogger(__name__)
QUEUE_COLUMNS = ["Name", "Size", "Speed", "ETA", "Progress"]


# ════════════════════════════════════════════════════════════════════════
#  Background Poller Thread
# ════════════════════════════════════════════════════════════════════════

class BackgroundPoller(QThread):
    """Thread-safe polling worker streaming aria2 stats & repack state to the UI."""

    stats_updated = pyqtSignal(list, dict)

    def __init__(self, controller: DownloadController, repack_mgr: RepackManager, interval_ms: int = 600):
        super().__init__()
        self.ctrl = controller
        self.repack_mgr = repack_mgr
        self.interval = interval_ms / 1000.0
        self._running = True

    def run(self):
        while self._running:
            try:
                stats = self.ctrl.get_all_stats()
                global_stats = self.ctrl.get_global_stats()
                self.repack_mgr.update_status()
                if self._running:
                    self.stats_updated.emit(stats, global_stats)
            except Exception as e:
                logger.debug("Polling error: %s", e)

            slice_count = max(1, int(self.interval * 10))
            for _ in range(slice_count):
                if not self._running:
                    break
                time.sleep(0.1)

    def stop(self):
        self._running = False
        try:
            self.wait(1500)
        except Exception:
            pass


# ════════════════════════════════════════════════════════════════════════
#  Main Workstation Window
# ════════════════════════════════════════════════════════════════════════

class MainWindow(QMainWindow):
    """HyDownload Manager — Cross-Platform Workstation Window."""

    # Emitted from the HTTP server thread; handled synchronously on the Qt main thread
    browser_download = pyqtSignal(dict, object, object)

    def __init__(self, mono_family: str):
        super().__init__()
        self.mono_family = mono_family
        self.setWindowTitle(DISPLAY_TITLE)
        self.resize(1160, 720)
        self.setMinimumSize(940, 580)

        # 1. Load persisted download path, pairing token, and start aria2c with per-launch RPC secret
        self.last_download_dir: Path = load_last_download_dir()
        self.last_download_dir.mkdir(parents=True, exist_ok=True)
        self.pairing_token: str = get_or_create_pairing_token()

        try:
            self.engine = Aria2Engine(download_dir=self.last_download_dir, connections=16, splits=16).start()
        except Aria2EngineError as e:
            QMessageBox.critical(self, "Engine Failure", f"Could not start aria2 daemon:\n{e}")
            sys.exit(1)

        self.ctrl = DownloadController(self.engine)
        self.repack_mgr = RepackManager(self.ctrl, default_dir=self.last_download_dir)
        self.sleep_preventer = SleepPreventer()
        self.clipboard_enabled = True
        self.known_clipboard_text = ""

        # Restore persisted queue metadata & archive groups
        session = load_session_state()
        self.gids_order: list[str] = list(session.get("gids_order", []))
        self._source_urls: dict[str, str] = dict(session.get("source_urls", {}))
        self.repack_mgr.load_serialized(session.get("repack_groups", []))
        try:
            self.repack_mgr.rebind_restored_downloads(self.ctrl.get_all_stats())
        except Exception as e:
            logger.warning("Could not rebind restored archive parts: %s", e)

        self.last_completed_gids: set[str] = set()
        self._latest_stats: dict[str, DownloadStats] = {}
        self._active_category: str = "all"
        self._inspector_collapsed: bool = False
        self._last_inspector_sizes: list[int] = [420, 175]

        # 2. Wire thread-safe browser download signal & start authenticated listener
        self.browser_download.connect(self._handle_browser_download)
        self.interceptor = BrowserInterceptorServer(
            port=6801,
            on_download=self._on_browser_interception,
            pairing_token=self.pairing_token,
        ).start()

        # 3. Build Workstation Layout
        self._build_menu_actions()
        self._build_ui()
        self._build_tray_icon()

        # 4. Start Background Poller
        self.poller = BackgroundPoller(self.ctrl, self.repack_mgr, interval_ms=600)
        self.poller.stats_updated.connect(self._on_stats_updated)
        self.poller.start()

        # 5. Clipboard Monitor Timer
        self.clipboard_timer = QTimer(self)
        self.clipboard_timer.timeout.connect(self._check_clipboard)
        self.clipboard_timer.start(1500)

    # ── Menu Shortcuts ──────────────────────────────────────────────────

    def _build_menu_actions(self):
        mb = self.menuBar()
        file_menu = mb.addMenu("&File")
        act_add = QAction("&Add URL / Magnet…", self)
        act_add.setShortcut(QKeySequence("Ctrl+N"))
        act_add.triggered.connect(lambda: self._on_add_download_dialog())
        file_menu.addAction(act_add)

        act_torrent = QAction("Open &Torrent File…", self)
        act_torrent.setShortcut(QKeySequence("Ctrl+O"))
        act_torrent.triggered.connect(self._on_open_torrent)
        file_menu.addAction(act_torrent)

        act_folder = QAction("Open Downloads Folder", self)
        act_folder.triggered.connect(lambda: reveal_in_file_manager(self.last_download_dir))
        file_menu.addAction(act_folder)

        file_menu.addSeparator()
        act_quit = QAction("&Quit", self)
        act_quit.setShortcut(QKeySequence("Ctrl+Q"))
        act_quit.triggered.connect(self.close)
        file_menu.addAction(act_quit)

        queue_menu = mb.addMenu("&Queue")
        act_p = QAction("Pause All", self)
        act_p.triggered.connect(self.ctrl.pause_all)
        queue_menu.addAction(act_p)

        act_r = QAction("Resume All", self)
        act_r.triggered.connect(self.ctrl.resume_all)
        queue_menu.addAction(act_r)

        act_purge = QAction("Purge Completed / Removed", self)
        act_purge.triggered.connect(self.ctrl.purge_completed)
        queue_menu.addAction(act_purge)

    # ── Main UI Assembly ────────────────────────────────────────────────

    def _build_ui(self):
        root = QWidget()
        root_layout = QHBoxLayout(root)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        root_layout.addWidget(self._build_sidebar())

        right_col = QWidget()
        right_layout = QVBoxLayout(right_col)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(0)

        right_layout.addWidget(self._build_top_toolbar())

        self.splitter = QSplitter(Qt.Orientation.Vertical)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(self._build_transfer_tree())
        self.splitter.addWidget(self._build_inspector_panel())
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        self.splitter.setSizes([430, 175])
        right_layout.addWidget(self.splitter, stretch=1)

        right_layout.addWidget(self._build_global_status_bar())
        root_layout.addWidget(right_col, stretch=1)

        self.setCentralWidget(root)

    def _build_sidebar(self) -> QFrame:
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(210)

        vbox = QVBoxLayout(sidebar)
        vbox.setContentsMargins(12, 16, 12, 14)
        vbox.setSpacing(6)

        title = QLabel(DISPLAY_TITLE)
        title.setObjectName("SidebarTitle")
        title.setContentsMargins(6, 0, 0, 10)
        vbox.addWidget(title)

        self._nav_buttons: dict[str, SidebarNavButton] = {}
        for key, label, icon_kind in [
            ("all", "All Transfers", "all"),
            ("downloading", "Downloading", "download"),
            ("torrents", "Seeding / Torrents", "upload"),
            ("archives", "Split Archives", "folder"),
            ("completed", "Completed", "check"),
        ]:
            btn = SidebarNavButton(key, label, icon_kind)
            btn.clicked.connect(self._on_category_selected)
            self._nav_buttons[key] = btn
            vbox.addWidget(btn)

        self._nav_buttons["all"].set_active(True)
        vbox.addStretch(1)

        rpc_card = QFrame()
        rpc_card.setObjectName("RpcStatusCard")
        rpc_layout = QVBoxLayout(rpc_card)
        rpc_layout.setContentsMargins(12, 10, 12, 10)
        rpc_layout.setSpacing(4)

        top_row = QHBoxLayout()
        top_row.setSpacing(6)
        term_lbl = QLabel()
        term_lbl.setPixmap(make_vector_icon("terminal", COLOR_TEXT, 14).pixmap(14, 14))
        term_lbl.setStyleSheet("background: transparent;")
        top_row.addWidget(term_lbl)

        rpc_title = QLabel("aria2c RPC")
        rpc_title.setObjectName("RpcTitleLabel")
        top_row.addWidget(rpc_title, stretch=1)

        self.rpc_dot = QLabel("●")
        self.rpc_dot.setStyleSheet(f"color: {COLOR_TEXT}; font-size: 10px; background: transparent;")
        top_row.addWidget(self.rpc_dot)
        rpc_layout.addLayout(top_row)

        self.lbl_rpc_sub = QLabel(f"Connected (localhost:{self.engine.rpc_port})")
        self.lbl_rpc_sub.setObjectName("RpcSubtitleLabel")
        self.lbl_rpc_sub.setFont(make_mono_font(self.mono_family, 11))
        rpc_layout.addWidget(self.lbl_rpc_sub)

        vbox.addWidget(rpc_card)
        return sidebar

    def _build_top_toolbar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("TopToolbar")
        bar.setFixedHeight(52)

        hbox = QHBoxLayout(bar)
        hbox.setContentsMargins(14, 8, 14, 8)
        hbox.setSpacing(8)

        btn_add = QPushButton("+ Add URL / Magnet")
        btn_add.setObjectName("PrimaryCtaBtn")
        btn_add.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_add.clicked.connect(lambda: self._on_add_download_dialog())
        hbox.addWidget(btn_add)

        hbox.addStretch(1)

        for icon_kind, tip, slot in [
            ("play", "Start / Resume Selected", self._on_resume_selected),
            ("pause", "Pause Selected", self._on_pause_selected),
            ("trash", "Remove Selected", self._on_delete_selected),
            ("gear", "Settings & Browser Extension", self._on_open_settings),
        ]:
            b = QPushButton()
            b.setObjectName("ToolbarIconBtn")
            b.setIcon(make_vector_icon(icon_kind, COLOR_TEXT, 16))
            b.setIconSize(QSize(16, 16))
            b.setFixedSize(32, 32)
            b.setToolTip(tip)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(slot)
            hbox.addWidget(b)

        self.btn_sleep_guard = QPushButton("Sleep Guard: ON")
        self.btn_sleep_guard.setObjectName("SleepGuardBtn")
        self.btn_sleep_guard.setCheckable(True)
        self.btn_sleep_guard.setChecked(True)
        self.btn_sleep_guard.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sleep_guard.setToolTip("Prevent system sleep while downloads are active")
        self.btn_sleep_guard.toggled.connect(self._on_sleep_guard_toggled)
        hbox.addWidget(self.btn_sleep_guard)

        online = self.interceptor.is_running
        pill_text = f"● Browser Catcher :{self.interceptor.port}" if online else "○ Catcher Offline"
        self.btn_interceptor = QPushButton(pill_text)
        self.btn_interceptor.setObjectName("InterceptorPill")
        self.btn_interceptor.setProperty("online", "true" if online else "false")
        self.btn_interceptor.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_interceptor.setToolTip("Click to view Browser Extension & Pairing Token")
        self.btn_interceptor.clicked.connect(self._on_open_settings)
        hbox.addWidget(self.btn_interceptor)

        return bar

    def _build_transfer_tree(self) -> QTreeWidget:
        self.tree = QTreeWidget()
        self.tree.setObjectName("TransferTree")
        self.tree.setColumnCount(len(QUEUE_COLUMNS))
        self.tree.setHeaderLabels(QUEUE_COLUMNS)
        self.tree.setAlternatingRowColors(True)
        self.tree.setRootIsDecorated(True)
        self.tree.setIndentation(20)
        self.tree.setUniformRowHeights(True)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tree.setItemDelegate(TransferItemDelegate(self.mono_family, self.tree))

        hdr = self.tree.header()
        hdr.setStretchLastSection(False)
        hdr.setSectionResizeMode(COL_NAME, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(COL_SIZE, QHeaderView.ResizeMode.Fixed)
        hdr.setSectionResizeMode(COL_SPEED, QHeaderView.ResizeMode.Fixed)
        hdr.setSectionResizeMode(COL_ETA, QHeaderView.ResizeMode.Fixed)
        hdr.setSectionResizeMode(COL_PROGRESS, QHeaderView.ResizeMode.Fixed)
        self.tree.setColumnWidth(COL_SIZE, 95)
        self.tree.setColumnWidth(COL_SPEED, 105)
        self.tree.setColumnWidth(COL_ETA, 145)
        self.tree.setColumnWidth(COL_PROGRESS, 210)

        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._on_tree_context_menu)
        self.tree.itemDoubleClicked.connect(lambda *_: self._on_view_details_selected())
        self.tree.itemSelectionChanged.connect(self._refresh_inspector_panel)

        return self.tree

    def _build_inspector_panel(self) -> QFrame:
        self.inspector_container = QFrame()
        self.inspector_container.setObjectName("InspectorContainer")
        self.inspector_container.setMinimumHeight(34)

        vbox = QVBoxLayout(self.inspector_container)
        vbox.setContentsMargins(14, 6, 14, 10)
        vbox.setSpacing(8)

        hdr = QWidget()
        hdr.setObjectName("InspectorHeader")
        hdr.setFixedHeight(24)
        h_layout = QHBoxLayout(hdr)
        h_layout.setContentsMargins(0, 0, 0, 0)

        lbl_title = QLabel("Inspector Panel")
        lbl_title.setObjectName("InspectorTitle")
        h_layout.addWidget(lbl_title)
        h_layout.addStretch(1)

        self.btn_toggle_inspector = QPushButton()
        self.btn_toggle_inspector.setObjectName("InspectorToggleBtn")
        self.btn_toggle_inspector.setIcon(make_vector_icon("chevron_up", COLOR_TEXT, 14))
        self.btn_toggle_inspector.setFixedSize(24, 24)
        self.btn_toggle_inspector.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_toggle_inspector.clicked.connect(self._toggle_inspector)
        h_layout.addWidget(self.btn_toggle_inspector)
        vbox.addWidget(hdr)

        self.inspector_body = QWidget()
        cards_row = QHBoxLayout(self.inspector_body)
        cards_row.setContentsMargins(0, 0, 0, 0)
        cards_row.setSpacing(12)

        left_card = QFrame()
        left_card.setObjectName("TelemetryCard")
        l_vbox = QVBoxLayout(left_card)
        l_vbox.setContentsMargins(12, 10, 12, 10)
        l_vbox.setSpacing(6)
        self.lbl_spark_title = QLabel("Throughput Telemetry")
        self.lbl_spark_title.setObjectName("CardTitle")
        l_vbox.addWidget(self.lbl_spark_title)
        self.sparkline = SparklineWidget()
        l_vbox.addWidget(self.sparkline, stretch=1)
        cards_row.addWidget(left_card, stretch=1)

        right_card = QFrame()
        right_card.setObjectName("TelemetryCard")
        r_vbox = QVBoxLayout(right_card)
        r_vbox.setContentsMargins(12, 10, 12, 10)
        r_vbox.setSpacing(6)
        self.lbl_chunk_title = QLabel("Transfer Progress Bar")
        self.lbl_chunk_title.setObjectName("CardTitle")
        r_vbox.addWidget(self.lbl_chunk_title)
        self.chunk_map = ChunkMapWidget()
        r_vbox.addWidget(self.chunk_map)

        self.lbl_telemetry_stats = QLabel("Average —, Peak —")
        self.lbl_telemetry_stats.setObjectName("CardSubtitle")
        self.lbl_telemetry_stats.setFont(make_mono_font(self.mono_family, 11))
        r_vbox.addWidget(self.lbl_telemetry_stats)

        self.lbl_archive_meta = QLabel("")
        self.lbl_archive_meta.setObjectName("CardSubtitle")
        self.lbl_archive_meta.setFont(make_mono_font(self.mono_family, 10))
        self.lbl_archive_meta.setVisible(False)
        r_vbox.addWidget(self.lbl_archive_meta)
        r_vbox.addStretch(1)

        cards_row.addWidget(right_card, stretch=1)
        vbox.addWidget(self.inspector_body, stretch=1)
        return self.inspector_container

    def _build_global_status_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("GlobalStatusBar")
        bar.setFixedHeight(28)

        hbox = QHBoxLayout(bar)
        hbox.setContentsMargins(14, 0, 14, 0)
        mono = make_mono_font(self.mono_family, 11)

        self.lbl_global_speed = QLabel("▼ 0.0 B/s   ▲ 0.0 B/s")
        self.lbl_global_speed.setObjectName("GlobalStatusLabel")
        self.lbl_global_speed.setFont(mono)
        hbox.addWidget(self.lbl_global_speed)

        hbox.addStretch(1)

        self.lbl_active_tasks = QLabel("Active Tasks: 0")
        self.lbl_active_tasks.setObjectName("GlobalStatusLabel")
        self.lbl_active_tasks.setFont(mono)
        hbox.addWidget(self.lbl_active_tasks)

        return bar

    # ── System Tray Icon ────────────────────────────────────────────────

    def _build_tray_icon(self):
        self.tray = QSystemTrayIcon(self)
        pix = QPixmap(16, 16)
        pix.fill(Qt.GlobalColor.transparent)
        p = QPainter(pix)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setBrush(QColor(COLOR_BLUE))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(2, 2, 12, 12)
        p.end()

        self.tray.setIcon(QIcon(pix))
        self.tray.setToolTip(DISPLAY_TITLE)

        menu = QMenu()
        menu.addAction(f"Show {DISPLAY_TITLE}", self._restore_from_tray)
        menu.addSeparator()
        menu.addAction("Pause All", self.ctrl.pause_all)
        menu.addAction("Resume All", self.ctrl.resume_all)
        menu.addSeparator()
        menu.addAction("Quit", self.close)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self._restore_from_tray()

    def _restore_from_tray(self):
        self.show()
        self.raise_()
        self.activateWindow()

    # ── Sidebar & Inspector Toggles ─────────────────────────────────────

    @pyqtSlot(str)
    def _on_category_selected(self, key: str):
        self._active_category = key
        for k, btn in self._nav_buttons.items():
            btn.set_active(k == key)
        self._rebuild_tree()

    def _toggle_inspector(self):
        self._inspector_collapsed = not self._inspector_collapsed
        if self._inspector_collapsed:
            self._last_inspector_sizes = self.splitter.sizes()
            self.inspector_body.setVisible(False)
            self.btn_toggle_inspector.setIcon(make_vector_icon("chevron_down", COLOR_TEXT, 14))
            total = sum(self._last_inspector_sizes)
            self.splitter.setSizes([max(200, total - 36), 36])
        else:
            self.inspector_body.setVisible(True)
            self.btn_toggle_inspector.setIcon(make_vector_icon("chevron_up", COLOR_TEXT, 14))
            self.splitter.setSizes(self._last_inspector_sizes)

    @pyqtSlot(bool)
    def _on_sleep_guard_toggled(self, checked: bool):
        self.sleep_preventer.enabled = checked
        self.btn_sleep_guard.setText("Sleep Guard: ON" if checked else "Sleep Guard: OFF")

    def _persist_session(self):
        save_session_state(
            self.gids_order,
            self._source_urls,
            self.repack_mgr.to_serializable(),
        )

    # ── Add Downloads / Settings Slots ──────────────────────────────────

    @pyqtSlot()
    def _on_add_download_dialog(self, initial_url: str = ""):
        dlg = AddDownloadDialog(
            self,
            default_dir=self.last_download_dir,
            initial_text=initial_url,
            repack_mgr=self.repack_mgr,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        raw = dlg.input_edit.toPlainText().strip()
        if not raw:
            return

        folder = dlg.dir_field.text().strip() or str(self.last_download_dir)
        try:
            folder_path = Path(folder).expanduser().resolve()
            folder_path.mkdir(parents=True, exist_ok=True)
            self.last_download_dir = folder_path
            save_last_download_dir(folder_path)
        except Exception as e:
            QMessageBox.critical(self, "Invalid Folder", str(e))
            return

        archive_clusters, single_urls = partition_pasted_links(raw, self.repack_mgr)

        for title, items in archive_clusters.items():
            grp = self.repack_mgr.create_group(
                title=title,
                link_items=items,
                download_dir=folder_path / title,
                auto_extract=dlg.chk_auto_extract.isChecked(),
                auto_verify=dlg.chk_auto_verify.isChecked(),
                sequential=dlg.chk_sequential.isChecked(),
            )
            self.repack_mgr.start_group(grp.group_id)

        for line in single_urls:
            try:
                dl = self.ctrl.add(line, download_dir=folder_path)
                self.gids_order.append(dl.gid)
                self._source_urls[dl.gid] = line
            except Exception as e:
                QMessageBox.critical(self, "Add Failed", f"{line[:60]}:\n{e}")

        self._persist_session()
        self._rebuild_tree()

    @pyqtSlot()
    def _on_open_torrent(self):
        path, _ = QFileDialog.getOpenFileName(self, "Select .torrent File", "", "Torrent Files (*.torrent);;All (*)")
        if path:
            self._on_add_download_dialog(initial_url=path)

    @pyqtSlot()
    def _on_open_settings(self):
        dlg = SettingsDialog(
            self,
            download_dir=self.last_download_dir,
            clipboard_enabled=self.clipboard_enabled,
            sleep_enabled=self.sleep_preventer.enabled,
            pairing_token=self.pairing_token,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted:
            new_dir = dlg.dir_field.text().strip()
            if new_dir:
                p = Path(new_dir).expanduser().resolve()
                p.mkdir(parents=True, exist_ok=True)
                self.last_download_dir = p
                save_last_download_dir(p)
            self.clipboard_enabled = dlg.chk_clipboard.isChecked()
            self.btn_sleep_guard.setChecked(dlg.chk_sleep.isChecked())

    # ── Selection & Queue Controls ──────────────────────────────────────

    def _selected_items(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for it in self.tree.selectedItems():
            kind = it.data(0, ROLE_KIND)
            item_id = it.data(0, ROLE_ID)
            if kind and item_id:
                out.append((kind, item_id))
        return out

    def _selected_gids(self) -> list[str]:
        gids: list[str] = []
        groups_by_id = {g.group_id: g for g in self.repack_mgr.get_groups_snapshot()}
        for kind, item_id in self._selected_items():
            if kind == "download":
                gids.append(item_id)
            elif kind == "repack_group":
                grp = groups_by_id.get(item_id)
                if grp:
                    gids.extend([p.gid for p in grp.parts if p.gid])
        return gids

    @pyqtSlot()
    def _on_pause_selected(self):
        for gid in self._selected_gids():
            try:
                self.ctrl.pause(gid)
            except Exception:
                pass

    @pyqtSlot()
    def _on_resume_selected(self):
        for gid in self._selected_gids():
            try:
                self.ctrl.resume(gid)
            except Exception:
                pass

    @pyqtSlot()
    def _on_delete_selected(self):
        sel = self._selected_items()
        if not sel:
            return
        if QMessageBox.question(self, "Remove Transfers", f"Remove {len(sel)} selected item(s)?") != QMessageBox.StandardButton.Yes:
            return
        for kind, item_id in sel:
            if kind == "download":
                try:
                    self.ctrl.cancel(item_id)
                except Exception:
                    pass
                if item_id in self.gids_order:
                    self.gids_order.remove(item_id)
                self._source_urls.pop(item_id, None)
            elif kind == "repack_group":
                with self.repack_mgr._lock:
                    grp = self.repack_mgr.groups.pop(item_id, None)
                if grp:
                    for p in grp.parts:
                        if p.gid:
                            try:
                                self.ctrl.cancel(p.gid)
                            except Exception:
                                pass
        self._persist_session()
        self._rebuild_tree()

    def _resolve_selected_path(self) -> Path:
        sel = self._selected_items()
        if sel:
            kind, item_id = sel[0]
            if kind == "download":
                st = self._latest_stats.get(item_id)
                if st and st.files:
                    return Path(st.files[0])
            elif kind == "repack_group":
                grp = next((g for g in self.repack_mgr.get_groups_snapshot() if g.group_id == item_id), None)
                if grp:
                    return grp.extract_dir if (grp.extract_dir and grp.extract_dir.exists()) else grp.download_dir
        return self.last_download_dir

    def _on_open_selected_file(self):
        target = self._resolve_selected_path()
        if not target.exists():
            reveal_in_file_manager(target)
            return
        try:
            if IS_MACOS:
                subprocess.Popen(["open", str(target)])
            elif IS_WINDOWS:
                import os
                os.startfile(str(target))
            else:
                subprocess.Popen(["xdg-open", str(target)])
        except Exception:
            reveal_in_file_manager(target)

    def _on_reveal_selected(self):
        reveal_in_file_manager(self._resolve_selected_path())

    def _on_copy_selected_url(self):
        sel = self._selected_items()
        if not sel:
            return
        kind, item_id = sel[0]
        if kind == "download":
            text = self._source_urls.get(item_id) or item_id
            QApplication.clipboard().setText(text)
        elif kind == "repack_group":
            grp = next((g for g in self.repack_mgr.get_groups_snapshot() if g.group_id == item_id), None)
            if grp:
                QApplication.clipboard().setText("\n".join(p.url for p in grp.parts))

    def _on_force_extract_group(self, group_id: str):
        with self.repack_mgr._lock:
            grp = self.repack_mgr.groups.get(group_id)
            if not grp:
                return
            if grp.status in (RepackStatus.VERIFYING, RepackStatus.EXTRACTING):
                return
            grp.status = RepackStatus.EXTRACTING
            grp.status_message = "Extracting..."
        threading.Thread(target=self.repack_mgr._post_process_worker, args=(grp,), daemon=True).start()

    def _on_tree_context_menu(self, pos):
        sel = self._selected_items()
        if not sel:
            return
        kind, item_id = sel[0]
        m = QMenu(self)
        m.addAction("Open File / Folder", self._on_open_selected_file)
        m.addAction(get_reveal_label(), self._on_reveal_selected)
        m.addAction("Copy URL / Magnet", self._on_copy_selected_url)
        m.addSeparator()
        m.addAction("Start / Resume", self._on_resume_selected)
        m.addAction("Pause", self._on_pause_selected)
        if kind == "repack_group":
            m.addAction("Force Extract (7z)", lambda: self._on_force_extract_group(item_id))
        if kind == "download":
            m.addAction("Open Inspector Dialog", self._on_view_details_selected)
        m.addSeparator()
        m.addAction("Remove", self._on_delete_selected)
        m.exec(self.tree.viewport().mapToGlobal(pos))

    def _on_view_details_selected(self):
        gids = self._selected_gids()
        if not gids:
            return
        try:
            stats = self.ctrl.get_stats(gids[0])
            DownloadDetailsDialog(self, stats, self.last_download_dir).exec()
        except Exception as e:
            QMessageBox.warning(self, "Details", f"Could not fetch details:\n{e}")

    # ── Live Stats Synchronization (Thread-Safe Slot) ───────────────────

    def _repack_gids(self, groups: list) -> set[str]:
        gids: set[str] = set()
        for grp in groups:
            for p in grp.parts:
                if p.gid:
                    gids.add(p.gid)
        return gids

    @pyqtSlot(list, dict)
    def _on_stats_updated(self, all_stats: list[DownloadStats], global_stats: dict):
        groups = self.repack_mgr.get_groups_snapshot()

        meta_replaced: set[str] = set()
        for s in all_stats:
            if s.is_metadata and s.followed_by:
                for target_gid in s.followed_by:
                    meta_replaced.add(s.gid)
                    if s.gid in self.gids_order and target_gid not in self.gids_order:
                        idx = self.gids_order.index(s.gid)
                        self.gids_order[idx] = target_gid

        repack_gids = self._repack_gids(groups)
        existing_gids = set(self.gids_order)
        for s in all_stats:
            if s.gid in meta_replaced or s.gid in repack_gids:
                continue
            if s.gid not in existing_gids:
                self.gids_order.append(s.gid)
                existing_gids.add(s.gid)

            if s.is_complete and not s.is_metadata and s.gid not in self.last_completed_gids:
                self.last_completed_gids.add(s.gid)
                notif_msg = f"{s.name}\nCompleted in {s.duration_human} (Avg: {s.avg_speed_human}, Peak: {s.max_speed_human})"
                send_notification("Download Complete", notif_msg, APP_NAME, tray_icon=self.tray)

        self.gids_order = [g for g in self.gids_order if g not in meta_replaced and g not in repack_gids]
        self._latest_stats = {s.gid: s for s in all_stats}

        standalone = [self._latest_stats[g] for g in self.gids_order if g in self._latest_stats]
        cnt_all = len(standalone) + len(groups)
        cnt_dl = sum(1 for s in standalone if s.is_active) + sum(
            1 for g in groups if g.status in (RepackStatus.DOWNLOADING, RepackStatus.VERIFYING, RepackStatus.EXTRACTING)
        )
        cnt_tor = sum(1 for s in standalone if (s.num_peers > 0 or s.num_seeders > 0 or s.is_metadata))
        cnt_arch = len(groups)
        cnt_done = sum(1 for s in standalone if s.is_complete) + sum(
            1 for g in groups if g.status == RepackStatus.COMPLETED
        )

        self._nav_buttons["all"].set_count(cnt_all)
        self._nav_buttons["downloading"].set_count(cnt_dl)
        self._nav_buttons["torrents"].set_count(cnt_tor)
        self._nav_buttons["archives"].set_count(cnt_arch)
        self._nav_buttons["completed"].set_count(cnt_done)

        self._rebuild_tree(groups)

        dl_bps = float(global_stats.get("download_speed", 0))
        ul_bps = float(global_stats.get("upload_speed", 0))
        dl_str = DownloadStats._humanize_speed(int(dl_bps))
        ul_str = DownloadStats._humanize_speed(int(ul_bps))
        active_n = int(global_stats.get("num_active", 0))

        self.lbl_global_speed.setText(f"▼ {dl_str}   ▲ {ul_str}")
        self.lbl_active_tasks.setText(f"Active Tasks: {active_n}")
        self.tray.setToolTip(f"{DISPLAY_TITLE} — ▼ {dl_str}")

        self.sparkline.push_sample(dl_bps)
        self._refresh_inspector_panel()
        self.sleep_preventer.sync_with_download_count(active_n)

    def _rebuild_tree(self, groups=None):
        if groups is None:
            groups = self.repack_mgr.get_groups_snapshot()
        sync_transfer_tree(
            self.tree,
            self.gids_order,
            self._latest_stats,
            groups,
            self._active_category,
            self._selected_items(),
        )

    # ── Inspector Panel Refresh ─────────────────────────────────────────

    def _refresh_inspector_panel(self):
        sel = self._selected_items()
        self.lbl_archive_meta.setVisible(False)
        groups = self.repack_mgr.get_groups_snapshot()

        if not sel:
            active = [s for s in self._latest_stats.values() if s.is_active]
            target = active[0] if active else (next(iter(self._latest_stats.values()), None))
            if target:
                self.chunk_map.update_state(target.progress, target.connections, target.is_complete, target.bitfield)
                self.lbl_chunk_title.setText(
                    "Connection Chunk Map (Bitfield)" if self.chunk_map.has_real_bitfield else "Transfer Progress Bar"
                )
                avg_s = target.avg_speed_human if target.avg_speed > 0 else "0.0 B/s"
                peak_s = target.max_speed_human if target.max_speed > 0 else "0.0 B/s"
                self.lbl_telemetry_stats.setText(f"Average {avg_s}, Peak {peak_s}")
            else:
                self.chunk_map.update_state(0.0, 0, False, "")
                self.lbl_chunk_title.setText("Transfer Progress Bar")
                self.lbl_telemetry_stats.setText("Average —, Peak —")
            return

        kind, item_id = sel[0]
        if kind == "download":
            st = self._latest_stats.get(item_id)
            if st:
                self.chunk_map.update_state(st.progress, st.connections, st.is_complete, st.bitfield)
                self.lbl_chunk_title.setText(
                    "Connection Chunk Map (Bitfield)" if self.chunk_map.has_real_bitfield else "Transfer Progress Bar"
                )
                avg_s = st.avg_speed_human if st.avg_speed > 0 else "0.0 B/s"
                peak_s = st.max_speed_human if st.max_speed > 0 else "0.0 B/s"
                self.lbl_telemetry_stats.setText(f"Average {avg_s}, Peak {peak_s}")
        elif kind == "repack_group":
            grp = next((g for g in groups if g.group_id == item_id), None)
            if grp:
                done = grp.status == RepackStatus.COMPLETED
                self.chunk_map.update_state(100.0 if done else grp.overall_progress, 16 if not done else 0, done, "")
                self.lbl_chunk_title.setText("Archive Batch Progress")
                self.lbl_telemetry_stats.setText(
                    f"Parts: {grp.completed_parts}/{grp.total_parts}  |  Status: {grp.status_message}"
                )
                ext = str(grp.extract_dir or grp.download_dir)
                verify_txt = "SHA-256/MD5 Auto-Verify" if grp.auto_verify else "Verify Off"
                self.lbl_archive_meta.setText(f"{verify_txt}  •  7z Output: {ext}")
                self.lbl_archive_meta.setVisible(True)

    # ── Browser Interception (Thread-Safe Signal + Ack) & Clipboard ─────

    def _on_browser_interception(self, data: dict) -> tuple[bool, str]:
        """Called on HTTP server thread; waits synchronously for Qt main thread acceptance."""
        ack = threading.Event()
        result: dict = {"ok": False, "msg": "Timed out waiting for UI"}
        self.browser_download.emit(data, ack, result)
        ack.wait(timeout=5.0)
        return bool(result.get("ok")), str(result.get("msg", ""))

    @pyqtSlot(dict, object, object)
    def _handle_browser_download(self, data: dict, ack: threading.Event, result: dict):
        url = data.get("url", "")
        fname = data.get("filename")
        options = {}
        raw_cookies = str(data.get("cookies") or "").replace("\r", "").replace("\n", "").strip()
        if raw_cookies:
            options["header"] = f"Cookie: {raw_cookies}"
        raw_referrer = str(data.get("referrer") or "").replace("\r", "").replace("\n", "").strip()
        if raw_referrer:
            options["referer"] = raw_referrer

        try:
            dl = self.ctrl.add(url, download_dir=self.last_download_dir, options=options)
            self.gids_order.append(dl.gid)
            self._source_urls[dl.gid] = url
            self._persist_session()
            send_notification("Caught from Browser", fname or dl.name, APP_NAME, tray_icon=self.tray)
            if not self.isVisible():
                self._restore_from_tray()
            result["ok"] = True
            result["msg"] = f"queued:{dl.gid}"
        except Exception as e:
            logger.error("Failed to add intercepted download: %s", e)
            result["ok"] = False
            result["msg"] = str(e)
        finally:
            ack.set()

    def _check_clipboard(self):
        if not self.clipboard_enabled:
            return
        text = QApplication.clipboard().text().strip()
        if not text or text == self.known_clipboard_text:
            return
        self.known_clipboard_text = text

        if is_clipboard_download_url(text):
            reply = QMessageBox.question(
                self,
                "Download Link Detected",
                f"A downloadable link was detected in your clipboard:\n\n{text[:120]}...\n\nQueue this download?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                self._on_add_download_dialog(initial_url=text)

    @pyqtSlot(str)
    def queue_external_uri(self, uri: str):
        """Queue a magnet: link or .torrent file received from OS FileOpen / CLI."""
        uri = (uri or "").strip()
        if not uri:
            return
        try:
            dl = self.ctrl.add(uri, download_dir=self.last_download_dir)
            self.gids_order.append(dl.gid)
            self._source_urls[dl.gid] = uri
            self._persist_session()
            send_notification("Magnet / Torrent Added", dl.name, APP_NAME, tray_icon=self.tray)
            self._restore_from_tray()
        except Exception as e:
            logger.error("Failed to queue external URI %s: %s", uri[:80], e)
            QMessageBox.warning(self, "Add Failed", f"Could not add transfer:\n{e}")

    # ── Graceful Teardown ───────────────────────────────────────────────

    def closeEvent(self, event):
        if getattr(self, "_shutdown_done", False):
            event.accept()
            return
        self._shutdown_done = True
        try:
            self._persist_session()
        except Exception:
            pass
        for fn in (
            lambda: self.clipboard_timer.stop() if hasattr(self, "clipboard_timer") else None,
            lambda: self.tray.hide() if hasattr(self, "tray") else None,
            lambda: self.poller.stop() if hasattr(self, "poller") else None,
            lambda: self.interceptor.stop() if hasattr(self, "interceptor") else None,
            lambda: self.sleep_preventer.stop() if hasattr(self, "sleep_preventer") else None,
            lambda: self.engine.stop() if hasattr(self, "engine") else None,
        ):
            try:
                fn()
            except Exception:
                pass
        event.accept()


# ════════════════════════════════════════════════════════════════════════
#  Main Entrypoint & OS URL / FileOpen Application Wrapper
# ════════════════════════════════════════════════════════════════════════

class HyDownloadApplication(QApplication):
    """QApplication subclass that intercepts macOS QFileOpenEvent for magnet: and .torrent."""

    open_uri_requested = pyqtSignal(str)

    def event(self, e) -> bool:
        if e.type() == QEvent.Type.FileOpen:
            url_str = e.url().toString() if hasattr(e, "url") else ""
            file_str = e.file() if hasattr(e, "file") else ""
            target = url_str or file_str
            if target:
                self.open_uri_requested.emit(target)
                return True
        return super().event(e)


def _forward_to_running_instance(uri: str, token: str, port: int = 6801) -> bool:
    """If HyDownload Manager is already running, forward the URI with the pairing token."""
    try:
        payload = json.dumps({"url": uri}).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/add",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "X-HyDownload-Token": token,
                "X-HyDownload-Source": "cli",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            return resp.status == 200
    except Exception:
        return False


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s")

    cli_uris = [
        a for a in sys.argv[1:]
        if a.lower().startswith("magnet:") or a.lower().endswith(".torrent")
    ]
    if cli_uris:
        token = get_or_create_pairing_token()
        if all(_forward_to_running_instance(u, token) for u in cli_uris):
            sys.exit(0)

    app = HyDownloadApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    app.setStyle(get_app_style())

    _, mono_family = configure_fonts(app)

    qss_path = get_resource_path("styles.qss")
    if qss_path.is_file():
        with open(qss_path, "r", encoding="utf-8") as f:
            app.setStyleSheet(f.read())
    else:
        logger.warning("styles.qss not found at %s", qss_path)

    window = MainWindow(mono_family=mono_family)
    app.aboutToQuit.connect(window.close)
    app.open_uri_requested.connect(window.queue_external_uri)
    window.show()

    for uri in cli_uris:
        QTimer.singleShot(250, lambda u=uri: window.queue_external_uri(u))

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
