"""HyDownload desktop window and operating-system entry points."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

from PyQt6.QtCore import QEvent, QSize, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QAction, QCursor, QDesktopServices, QKeySequence
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from app_state import (
    APP_NAME,
    APP_VERSION,
    STATE_DIR,
    get_or_create_pairing_token,
    load_last_download_dir,
    load_preferences,
    protect_legacy_files,
    rotate_pairing_token,
    save_last_download_dir,
    save_preferences,
)
from clipboard_monitor import ClipboardMonitor
from download_controller import DownloadStats, DownloadType
from hydownload.ui.instance import SingleInstance
from hydownload.ui.motion import MotionTabs, NoticePanel, Transition, duration
from platform_service import (
    SleepPreventer,
    get_app_style,
    get_resource_path,
    get_reveal_label,
    reveal_in_file_manager,
    send_notification,
)
from queue_manager import QueueCoordinator, partition_pasted_links
from repack_manager import RepackManager
from ui_components import (
    COLOR_BLUE,
    COLOR_MUTED,
    COLOR_TEXT,
    ROLE_ID,
    ROLE_KIND,
    ROLE_STATUS_RAW,
    AddDownloadDialog,
    ChunkMapWidget,
    FileSelectionDialog,
    PlaybackButton,
    ProfilePicker,
    SettingsDialog,
    SidebarNavButton,
    SparklineWidget,
    TransferItemDelegate,
    TransferTree,
    configure_fonts,
    icon_button,
    label,
    make_mono_font,
    make_vector_icon,
)

logger = logging.getLogger(__name__)
TITLE = "HyDownload Manager"
PROFILES = ("Smart Balance", "Maximum Speed", "Background")
CATEGORIES = {
    "all": ("All Transfers", "all"),
    "downloading": ("Downloading", "download"),
    "queued": ("Queued", "clock"),
    "paused": ("Paused", "pause"),
    "completed": ("Completed", "check"),
    "failed": ("Failed", "alert"),
    "torrents": ("Torrents", "torrent"),
    "archives": ("Split Archives", "archive"),
}

class MainWindow(QMainWindow):
    def __init__(self, mono_family: str, backend_factory=None):
        super().__init__()
        self._window_fade = Transition(self, self.setWindowOpacity)
        self.mono_family = mono_family
        self.setWindowTitle(TITLE)
        self.setWindowIcon(make_vector_icon("download", COLOR_BLUE, 28))
        self.resize(1160, 720)
        self.setMinimumSize(960, 570)
        self.setAcceptDrops(True)

        prefs = load_preferences()
        self.last_download_dir = load_last_download_dir()
        self.pairing_token = get_or_create_pairing_token()
        self.mode = prefs.get("mode") if prefs.get("mode") in PROFILES else PROFILES[0]
        endpoint = prefs.get("endpoint")
        self.endpoint = endpoint if isinstance(endpoint, str) else ""
        self.seed = bool(prefs.get("seed", False))
        self.sleep_preventer = SleepPreventer()
        self.sleep_preventer.enabled = bool(prefs.get("sleep", True))
        self.clipboard_monitor = ClipboardMonitor(self, interval_ms=1500, enabled=bool(prefs.get("clipboard", True)))
        self.clipboard_monitor.link_detected.connect(self._on_clipboard_link_detected)
        self.archive_parser = RepackManager(None, default_dir=self.last_download_dir)
        self.queue = QueueCoordinator(None, None)
        self.groups = []
        self.global_stats: dict = {}
        self._active_category = "all"
        self._inspector_key = None
        self._engine_port = 0
        self._browser_online = False
        self._closing = False
        self._stop_requested = False
        self._pending_uris: list[str] = []
        self._clipboard_url = ""
        self._files_key = None

        if backend_factory is None:
            from hydownload.backend import Backend
            backend_factory = Backend
        self.backend = backend_factory(self.last_download_dir, self.pairing_token, self)
        self.backend.updated.connect(self._on_stats_updated)
        self.backend.error.connect(self._on_backend_error)
        self.backend.notice.connect(self._on_backend_notice)
        self.backend.ready.connect(self._on_backend_ready)
        self.backend.finished.connect(self._on_backend_finished)

        self._build_ui()
        self._build_menu_actions()
        self._build_tray_icon()
        QApplication.instance().aboutToQuit.connect(self._finish_shutdown)
        self._refresh_tree()
        self.backend.start()
        self._configure_backend()
        self.clipboard_monitor.start()

    def _build_ui(self):
        root = QWidget()
        root.setObjectName("Canvas")
        outer = QHBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(self._build_sidebar())

        content = QWidget()
        main = QVBoxLayout(content)
        main.setContentsMargins(0, 0, 0, 0)
        main.setSpacing(0)
        main.addWidget(self._build_toolbar())


        self.notice_bar = NoticePanel()
        self.notice_bar.setObjectName("NoticeBar")
        notice_row = QHBoxLayout(self.notice_bar)
        notice_row.setContentsMargins(12, 4, 6, 4)
        self.notice_text = label(style="Muted")
        self.notice_text.setWordWrap(True)
        notice_row.addWidget(self.notice_text, 1)
        self.notice_action = QPushButton("Review Link")
        self.notice_action.clicked.connect(self._review_clipboard)
        notice_row.addWidget(self.notice_action)
        dismiss = icon_button("check", "Dismiss message")
        dismiss.clicked.connect(lambda: self.notice_bar.reveal(False))
        notice_row.addWidget(dismiss)
        main.addWidget(self.notice_bar)
        self.notice_bar.hide()

        self.splitter = QSplitter(Qt.Orientation.Vertical)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(self._build_transfer_tree())
        self.inspector_panel = self._build_inspector()
        self._inspector_max_height = self.inspector_panel.maximumHeight()
        self.splitter.addWidget(self.inspector_panel)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setSizes([430, 210])
        self._inspector_motion = Transition(self, self._resize_inspector)
        self._inspector_motion.finished.connect(self._finish_inspector)
        self._inspector_height = 210
        main.addWidget(self.splitter, 1)
        main.addWidget(self._build_status())
        outer.addWidget(content, 1)
        self.setCentralWidget(root)

    def _build_sidebar(self) -> QFrame:
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(210)

        vbox = QVBoxLayout(sidebar)
        vbox.setContentsMargins(12, 16, 12, 14)
        vbox.setSpacing(6)

        title = QLabel(TITLE)
        title.setObjectName("SidebarTitle")
        title.setContentsMargins(6, 0, 0, 10)
        vbox.addWidget(title)

        self._nav_buttons: dict[str, SidebarNavButton] = {}
        for key, (caption, icon_kind) in CATEGORIES.items():
            btn = SidebarNavButton(key, caption, icon_kind)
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

        self.engine_status = QLabel("Starting engine")
        self.engine_status.setObjectName("RpcSubtitleLabel")
        self.engine_status.setFont(make_mono_font(self.mono_family, 11))
        rpc_layout.addWidget(self.engine_status)

        self.search = QLineEdit()
        self.search.setObjectName("SearchBox")
        self.search.setPlaceholderText("Search transfers")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._refresh_tree)
        vbox.addWidget(self.search)
        vbox.addWidget(rpc_card)
        return sidebar

    def _build_toolbar(self) -> QFrame:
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
        self.profile = ProfilePicker()
        self.profile.setAccessibleName("Download speed profile")
        self.profile.setToolTip("Download speed profile")
        self.profile.addItems(PROFILES)
        self.profile.setCurrentText(self.mode)
        self.profile.currentTextChanged.connect(self._on_mode_changed)
        hbox.addWidget(self.profile)
        self.playback = PlaybackButton()
        self.playback.clicked.connect(self._toggle_playback)
        hbox.addWidget(self.playback)

        for icon_kind, tip, slot in [
            ("trash", "Remove Selected", self._remove_selected),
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
        self.btn_sleep_guard.setChecked(self.sleep_preventer.enabled)
        self.btn_sleep_guard.setText("Sleep Guard: ON" if self.sleep_preventer.enabled else "Sleep Guard: OFF")
        self.btn_sleep_guard.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sleep_guard.setToolTip("Prevent system sleep while downloads are active")
        self.btn_sleep_guard.toggled.connect(self._on_sleep_guard_toggled)
        hbox.addWidget(self.btn_sleep_guard)

        self.btn_interceptor = QPushButton("Catcher Offline")
        online = False
        self.btn_interceptor.setObjectName("InterceptorPill")
        self.btn_interceptor.setProperty("online", "true" if online else "false")
        self.btn_interceptor.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_interceptor.setToolTip("Click to view Browser Extension & Pairing Token")
        self.btn_interceptor.clicked.connect(self._on_open_settings)
        hbox.addWidget(self.btn_interceptor)

        return bar

    def _on_sleep_guard_toggled(self, checked):
        self.sleep_preventer.enabled = checked
        self.btn_sleep_guard.setText("Sleep Guard: ON" if checked else "Sleep Guard: OFF")
        save_preferences({"sleep": checked})
        self.sleep_preventer.sync_with_download_count(self.global_stats.get("num_active", 0))

    def _build_transfer_tree(self):
        self.tree = TransferTree()
        self.tree.setObjectName("TransferTree")
        self.tree.setAccessibleName("Transfers")
        self.tree.setColumnCount(5)
        self.tree.setHeaderLabels(["Name", "Size", "Speed", "ETA", "Progress"])
        self.tree.setAlternatingRowColors(True)
        self.tree.setIndentation(20)
        self.tree.setUniformRowHeights(True)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.setItemDelegate(TransferItemDelegate(self.mono_family, self.tree))
        header = self.tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column, width in enumerate((95, 105, 145, 210), 1):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
            self.tree.setColumnWidth(column, width)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._on_tree_context_menu)
        self.tree.row_action_requested.connect(self._on_row_action)
        self.tree.itemDoubleClicked.connect(lambda *_: self._show_inspector())
        self.tree.itemSelectionChanged.connect(self._refresh_inspector)
        self.tree.itemSelectionChanged.connect(self._sync_playback)
        self.tree.setAnimated(bool(duration(100)))
        return self.tree

    def _build_inspector(self):
        frame = QFrame()
        frame.setObjectName("InspectorContainer")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(11, 4, 11, 4)
        layout.setSpacing(3)
        top = QHBoxLayout()
        top.setSpacing(8)
        self.inspector_toggle = QPushButton("Inspector")
        self.inspector_toggle.setObjectName("TextButton")
        self.inspector_toggle.setIcon(make_vector_icon("chevron_down", COLOR_MUTED, 14))
        self.inspector_toggle.setCheckable(True)
        self.inspector_toggle.setToolTip("Toggle transfer inspector")

        top.addWidget(self.inspector_toggle)
        self.inspector_name = label(style="SmallMuted")
        self.inspector_name.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        top.addWidget(self.inspector_name, 1)
        layout.addLayout(top)

        self.inspector_tabs = MotionTabs()
        self.inspector_tabs.setObjectName("InspectorTabs")
        self.inspector_tabs.setMinimumHeight(155)
        self.inspector_tabs.tabBar().setExpanding(False)
        self.inspector_tabs.tabBar().setElideMode(Qt.TextElideMode.ElideNone)
        self.inspector_tabs.tabBar().setUsesScrollButtons(True)

        overview, overview_layout = self._inspector_page()
        self.overview_main = label("Select a transfer to inspect it.", "InspectorValue")
        self.overview_caption = label(style="Muted")
        self.overview_caption.setWordWrap(True)
        overview_layout.addWidget(self.overview_main)
        overview_layout.addWidget(self.overview_caption)
        overview_layout.addStretch()

        performance, performance_layout = self._inspector_page()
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

        self.performance_note = QLabel("Average —, Peak —")
        self.performance_note.setObjectName("CardSubtitle")
        self.performance_note.setFont(make_mono_font(self.mono_family, 11))
        r_vbox.addWidget(self.performance_note)

        self.lbl_archive_meta = QLabel("")
        self.lbl_archive_meta.setObjectName("CardSubtitle")
        self.lbl_archive_meta.setFont(make_mono_font(self.mono_family, 10))
        self.lbl_archive_meta.setVisible(False)
        r_vbox.addWidget(self.lbl_archive_meta)
        r_vbox.addStretch(1)

        cards_row.addWidget(right_card, stretch=1)
        performance_layout.addWidget(self.inspector_body)

        connections, connections_layout = self._inspector_page()
        self.connection_note = label("Select a transfer to see its connections.", "InspectorValue")
        self.connection_status = label(style="SmallMuted")

        connections_layout.addWidget(self.connection_note)
        connections_layout.addWidget(self.connection_status)
        connections_layout.addStretch()

        files, files_layout = self._inspector_page()
        self.file_list = QListWidget()
        self.file_list.setAccessibleName("Transfer files")
        files_layout.addWidget(self.file_list, 1)
        self.file_select = QPushButton("Select Files…")
        self.file_select.clicked.connect(self._on_select_files)
        files_layout.addWidget(self.file_select, 0, Qt.AlignmentFlag.AlignLeft)

        activity, activity_layout = self._inspector_page()
        self.activity_list = QListWidget()
        self.activity_list.setAccessibleName("Recent activity")
        activity_layout.addWidget(self.activity_list)

        for tab, name in (
            (overview, "Overview"), (performance, "Performance"), (connections, "Connections"),
            (files, "Files"), (activity, "Activity"),
        ):
            self.inspector_tabs.addTab(tab, name)
        layout.addWidget(self.inspector_tabs)
        self.inspector_tabs.setCurrentIndex(1)
        self.inspector_toggle.setChecked(True)
        self.inspector_toggle.toggled.connect(self._set_inspector_visible)
        return frame

    @staticmethod
    def _inspector_page():
        page = QWidget()
        body = QVBoxLayout(page)
        body.setContentsMargins(6, 7, 6, 3)
        body.setSpacing(5)
        return page, body

    def _build_status(self) -> QFrame:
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

    def _queue_menu(self, parent):
        menu = QMenu(parent)
        menu.addAction("Pause All", lambda: self.backend.submit("pause_all"))
        menu.addAction("Resume All", lambda: self.backend.submit("resume_all"))
        menu.addSeparator()
        menu.addAction("Clear Finished Results", lambda: self.backend.submit("purge"))
        return menu

    def _build_menu_actions(self):
        file_menu = self.menuBar().addMenu("&File")
        self._action(file_menu, "New Download…", "Ctrl+N", lambda: self._on_add_download_dialog())
        self._action(file_menu, "Open Torrent Files…", "Ctrl+O", self._on_open_torrent)
        file_menu.addAction("Open Downloads Folder", lambda: reveal_in_file_manager(self.last_download_dir))
        file_menu.addSeparator()
        settings = self._action(file_menu, "Settings…", "Ctrl+,", self._on_open_settings)
        settings.setMenuRole(QAction.MenuRole.PreferencesRole)
        quit_action = self._action(file_menu, "Quit HyDownload", "Ctrl+Q", self.close)
        quit_action.setMenuRole(QAction.MenuRole.QuitRole)

        menu = self._queue_menu(self)
        menu.setTitle("&Queue")
        self.menuBar().addMenu(menu)
        self._action(menu, "Pause Selected", "Ctrl+Shift+P", lambda: self._submit_selection("pause"))
        self._action(menu, "Resume Selected", "Ctrl+Shift+R", lambda: self._submit_selection("resume"))
        self._action(menu, "Remove Selected…", "Ctrl+Backspace", self._remove_selected)

        view = self.menuBar().addMenu("&View")
        self._action(view, "Search Transfers", "Ctrl+F", self.search.setFocus)
        self._action(view, "Toggle Inspector", "Ctrl+I", self.inspector_toggle.toggle)

    def _action(self, menu, title, shortcut, callback):
        action = QAction(title, self)
        action.setShortcut(QKeySequence(shortcut))
        action.triggered.connect(callback)
        menu.addAction(action)
        return action

    def _build_tray_icon(self):
        self.tray = QSystemTrayIcon(self.windowIcon(), self)
        self.tray.setToolTip(TITLE)
        tray_menu = self._queue_menu(self)
        tray_menu.insertAction(tray_menu.actions()[0], QAction("Show HyDownload", tray_menu, triggered=self._activate))
        tray_menu.addSeparator()
        tray_menu.addAction("Quit", self.close)
        self.tray_menu = tray_menu
        if sys.platform == "darwin":
            # Qt Cocoa can abort in NSEvent.clickCount during native menu
            # tracking. Leave the status item menu unset and show a widget
            # popup after the native click handler returns.
            self.tray.activated.connect(self._show_tray_menu, Qt.ConnectionType.QueuedConnection)
        else:
            self.tray.setContextMenu(tray_menu)
            self.tray.activated.connect(
                lambda reason: self._activate() if reason == QSystemTrayIcon.ActivationReason.Trigger else None
            )
        if self.tray.isSystemTrayAvailable():
            self.tray.show()

    def _show_tray_menu(self, reason):
        activation = QSystemTrayIcon.ActivationReason
        if self._closing or reason not in (activation.Trigger, activation.Context, activation.DoubleClick):
            return
        if not self.tray_menu.isVisible():
            self.tray_menu.popup(QCursor.pos())

    def _activate(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _on_category_selected(self, key):
        self._nav_buttons[self._active_category].set_active(False)
        self._active_category = key
        self._nav_buttons[key].set_active(True)

        self._refresh_tree()

    def _refresh_tree(self):
        search = self.search.text().strip()
        self.queue.refresh_tree(self.tree, self._active_category, self._selected_items(), groups=self.groups, search=search)
        self._sync_playback()
        self._refresh_inspector()

    def _archive_clusters(self, raw):
        groups, _ = partition_pasted_links(raw, self.archive_parser)
        return groups

    def _on_add_download_dialog(self, initial_url=""):
        dialog = AddDownloadDialog(self, self.last_download_dir, initial_url, self._archive_clusters)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        sources = dialog.input_edit.toPlainText().strip()
        try:
            folder = self._resolve_directory(dialog.dir_field.text())
        except (OSError, RuntimeError, ValueError) as exc:
            self._show_notice(f"Could not use the download folder. {exc}")
            return
        self._set_download_dir(folder)
        self.backend.submit(
            "add", sources, folder, dialog.chk_auto_extract.isChecked(),
            dialog.chk_auto_verify.isChecked(), dialog.chk_sequential.isChecked()
        )

    def _on_open_torrent(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "Open Torrent Files", "", "Torrent Files (*.torrent)")
        if paths:
            self._on_add_download_dialog("\n".join(paths))

    def _resolve_directory(self, path):
        directory = Path(path.strip() or self.last_download_dir).expanduser().resolve()
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _set_download_dir(self, path):
        if path != self.last_download_dir:
            self.last_download_dir = path
            save_last_download_dir(path)
            self._configure_backend()

    def _configure_backend(self):
        self.backend.submit("configure", self.last_download_dir, self.mode, self.endpoint, self.seed)

    def _on_mode_changed(self, mode):
        self.mode = mode
        save_preferences({"mode": mode})
        self._configure_backend()

    def _on_open_settings(self):
        dialog = SettingsDialog(
            self, self.last_download_dir, self.clipboard_monitor.enabled, self.sleep_preventer.enabled,
            self.pairing_token, self.endpoint, self.seed, self._diagnostics_text(),
        )
        dialog.rotate_requested.connect(lambda: self._rotate_pairing_token(dialog))
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            folder = self._resolve_directory(dialog.dir_field.text())
        except (OSError, RuntimeError, ValueError) as exc:
            self._show_notice(f"Could not use the download folder. {exc}")
            return
        self.last_download_dir = folder
        self.endpoint = dialog.endpoint
        self.seed = dialog.chk_seed.isChecked()
        self.clipboard_monitor.enabled = dialog.chk_clipboard.isChecked()
        self.sleep_preventer.enabled = dialog.chk_sleep.isChecked()
        self.btn_sleep_guard.setChecked(self.sleep_preventer.enabled)
        save_last_download_dir(folder)
        save_preferences({
            "endpoint": self.endpoint, "seed": self.seed,
            "clipboard": self.clipboard_monitor.enabled, "sleep": self.sleep_preventer.enabled,
        })
        self._configure_backend()

    def _rotate_pairing_token(self, dialog):
        try:
            self.pairing_token = rotate_pairing_token()
        except OSError as exc:
            QMessageBox.warning(dialog, "Pairing Token", f"Could not rotate the token. {exc}")
            return
        dialog.token_field.setText(self.pairing_token)
        self.backend.submit("token", self.pairing_token)

    def _diagnostics_text(self):
        stats = self.global_stats
        latency = stats.get("latency_ms")
        cap = stats.get("limit_bps", 0)
        activity = stats.get("activity", [])
        return "\n".join([
            f"{TITLE} {APP_VERSION}",
            f"Engine: {'Listening locally' if self._engine_port else 'Unavailable'}",
            f"Browser companion: {'Listening locally' if self._browser_online else 'Unavailable'}",
            f"Profile: {self.mode}",
            f"Independent latency endpoint: {'Enabled' if self.endpoint else 'Disabled'}",
            f"Latency: {latency:.0f} ms" if isinstance(latency, (float, int)) else "Latency: No sample",
            f"Download cap: {DownloadStats._humanize_speed(int(cap))}" if cap else "Download cap: Uncapped",
            str(stats.get("balance_status", "")),
            *map(str, activity[-12:]),
        ])

    @staticmethod
    def _item_key(item):
        return item.data(0, ROLE_KIND), item.data(0, ROLE_ID)

    def _selected_items(self):
        return [self._item_key(item) for item in self.tree.selectedItems() if all(self._item_key(item))]

    def _selection(self):
        items = self.tree.selectedItems()
        current = self.tree.currentItem()
        return current if current in items else (items[0] if items else None)

    def _selected_transfer(self):
        item = self._selection()
        if item is None:
            return None, None
        kind, identifier = self._item_key(item)
        if kind in ("download", "repack_part"):
            return self.queue.latest_stats.get(identifier), None
        group = next((group for group in self.groups if group.group_id == identifier), None)
        return None, group

    def _playback_targets(self):
        running, paused = {}, {}
        for item in self.tree.selectedItems():
            # An archive part always acts on the batch, even for multi-selection.
            if item.parent() is not None:
                item = item.parent()
            action = TransferItemDelegate.row_action(self.tree.indexFromItem(item))
            if action == "pause":
                running[self._item_key(item)] = None
            elif action == "play":
                paused[self._item_key(item)] = None
        if running:
            return "pause", list(running)
        return ("resume" if paused else ""), list(paused)

    def _sync_playback(self):
        self.playback.set_action(self._playback_targets()[0])

    def _toggle_playback(self):
        action, targets = self._playback_targets()
        if targets:
            self.backend.submit(action, targets)

    def _submit_selection(self, action):
        selected = self._selected_items()
        if selected:
            self.backend.submit(action, selected)

    def _remove_selected(self):
        selected = self._selected_items()
        if selected and QMessageBox.question(
            self, "Remove Transfers", f"Remove {len(selected)} selected {'transfer' if len(selected) == 1 else 'transfers'}?"
        ) == QMessageBox.StandardButton.Yes:
            self.backend.submit("remove", selected)

    def _on_row_action(self, action):
        if action == "details":
            self._show_inspector()
        elif action in ("play", "pause"):
            self._toggle_playback()
        elif action == "retry":
            item = self._selection()
            if item and item.data(3, ROLE_STATUS_RAW) == "authentication required":
                self._on_refresh_url()
            else:
                self._submit_selection("retry")
        else:
            self._submit_selection(action)

    def _on_tree_context_menu(self, pos):
        clicked = self.tree.itemAt(pos)
        if clicked and not clicked.isSelected():
            self.tree.setCurrentItem(clicked)
        item = self._selection()
        if item is None:
            return
        stats, group = self._selected_transfer()
        _, part = self._selected_archive_part()
        menu = QMenu(self)
        if stats or group:
            menu.addAction("Open File or Folder", self._open_file)
            menu.addAction(get_reveal_label(), lambda: reveal_in_file_manager(self._selected_path()))
        if (stats and self.queue.source_urls.get(stats.gid)) or group:
            menu.addAction("Copy Source Link", self._copy_source)
        if stats and getattr(stats, "is_torrent", False) and stats.files:
            menu.addAction("Select Torrent Files…", self._on_select_files)
        if group:
            menu.addAction("Extract Archive…", lambda: self._extract_group(group))
        if part and not part.completed:
            menu.addAction("Refresh Part URL…", self._on_refresh_url)
        elif stats and not getattr(stats, "is_torrent", False):
            menu.addAction("Refresh Download URL…", self._on_refresh_url)
        if group:
            parts = [
                part for part in group.parts
                if not part.completed and (not part.url or "fresh link" in group.status_message.lower())
            ]
            if parts:
                refresh_menu = menu.addMenu("Refresh Archive Part URL")
                for part in parts:
                    refresh_menu.addAction(
                        part.filename,
                        lambda checked=False, grp=group, member=part: self._on_refresh_url((grp, member)),
                    )
        menu.addAction("Show Inspector", self._show_inspector)
        menu.addSeparator()
        action, targets = self._playback_targets()
        if targets:
            menu.addAction(action.capitalize(), lambda: self.backend.submit(action, targets))
        if item.data(3, ROLE_STATUS_RAW) in ("error", "authentication required"):
            menu.addAction("Retry", lambda: self._on_row_action("retry"))
        menu.addSeparator()
        menu.addAction("Remove…", self._remove_selected)
        if not self.tree.viewport().rect().contains(pos):
            pos = self.tree.visualItemRect(item).center()
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def _selected_path(self):
        stats, group = self._selected_transfer()
        if stats and stats.files:
            return Path(stats.files[0])
        if group:
            return group.extract_dir if group.extract_dir and group.extract_dir.exists() else group.download_dir
        return self.last_download_dir

    def _open_file(self):
        path = self._selected_path()
        if path.suffix.lower() in {".app", ".exe", ".msi", ".dmg", ".pkg", ".sh", ".command",
                                    ".bat", ".cmd", ".ps1", ".lnk", ".desktop", ".url", ".scr"}:
            reveal_in_file_manager(path)
            return
        if not path.exists() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            reveal_in_file_manager(path)

    def _copy_source(self):
        stats, group = self._selected_transfer()
        source = self.queue.source_urls.get(stats.gid) if stats else "\n".join(part.url for part in group.parts) if group else ""
        if source:
            QApplication.clipboard().setText(source)

    def _extract_group(self, group):
        if QMessageBox.question(self, "Extract Archive", f"Extract {group.title} with 7-Zip?") == QMessageBox.StandardButton.Yes:
            self.backend.submit("extract", group.group_id)

    def _selected_archive_part(self):
        item = self._selection()
        if item is None or item.parent() is None or item.data(0, ROLE_KIND) != "repack_part":
            return None, None
        group_id = item.parent().data(0, ROLE_ID)
        group = next((group for group in self.groups if group.group_id == group_id), None)
        if group is None:
            return None, None
        part_id = item.data(0, ROLE_ID)
        return group, next((part for part in group.parts if (part.gid or part.filename) == part_id), None)

    def _on_refresh_url(self, archive_part=None):
        if not isinstance(archive_part, tuple):
            archive_part = self._selected_archive_part()
        group, part = archive_part
        stats, _ = self._selected_transfer()
        if stats is None and part is None:
            return
        result, accepted = QInputDialog.getText(
            self, "Refresh Download URL", "Paste a fresh HTTP or HTTPS URL for this file."
        )
        if not accepted:
            return
        source = result.strip()
        try:
            if DownloadType.detect(source) != DownloadType.HTTP:
                raise ValueError
        except ValueError:
            self._show_notice("Enter an HTTP or HTTPS URL to refresh this transfer.")
            return
        if part is not None:
            self.backend.submit("refresh_part", group.group_id, part.filename, source)
        else:
            self.backend.submit("refresh", stats.gid, source)

    def _on_select_files(self):
        stats, _ = self._selected_transfer()
        if stats is None or not getattr(stats, "is_torrent", False) or not stats.files:
            return
        filenames = getattr(stats, "file_names", None) or stats.files
        selected = getattr(stats, "selected_files", None)
        if selected is None:
            selected = list(range(1, len(filenames) + 1))
        dialog = FileSelectionDialog(self, filenames, selected)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.backend.submit("select_files", stats.gid, dialog.selected_indices())

    def _show_inspector(self):
        self.inspector_toggle.setChecked(True)
        self._refresh_inspector()

    def _set_inspector_visible(self, visible):
        panel = self.inspector_panel
        start = panel.height()
        if not visible and self._inspector_motion.state() == Transition.State.Stopped:
            self._inspector_height = start
        glyph = "chevron_down" if visible else "chevron_up"
        self.inspector_toggle.setIcon(make_vector_icon(glyph, COLOR_MUTED, 14))
        self.splitter.handle(1).setEnabled(False)
        self.inspector_tabs.setMinimumHeight(0)
        self.inspector_tabs.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Ignored)
        self.inspector_tabs.show()
        if visible:
            self._refresh_inspector()
        collapsed = self.inspector_toggle.sizeHint().height() + panel.layout().contentsMargins().top() * 2
        self._inspector_motion.play(start, self._inspector_height if visible else collapsed, 130)

    def _resize_inspector(self, height):
        self.inspector_panel.setMaximumHeight(height)
        available = self.splitter.height() - self.splitter.handleWidth()
        self.splitter.setSizes([max(1, available - height), height])

    def _finish_inspector(self):
        visible = self.inspector_toggle.isChecked()
        self.inspector_tabs.setVisible(visible)
        self.inspector_tabs.setMinimumHeight(155)
        self.inspector_tabs.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        if visible:
            self._resize_inspector(self._inspector_height)
            self.inspector_panel.setMaximumHeight(self._inspector_max_height)
        else:
            self._resize_inspector(self.inspector_panel.sizeHint().height())
        self.splitter.handle(1).setEnabled(visible)

    def _refresh_inspector(self):
        item = self._selection()
        key = self._item_key(item) if item else None
        self.inspector_name.setText(item.text(0) if item else "Select a transfer")
        self.inspector_name.setToolTip(item.text(0) if item else "")
        if key != self._inspector_key:
            self._inspector_key = key
            self.sparkline.clear_samples()
        if not self.inspector_toggle.isChecked():
            return
        stats, group = self._selected_transfer()
        inspected = [("download", stats.gid)] if stats else ([key] if key else [])
        info = self.queue.get_inspector_state(inspected, groups=self.groups)
        progress = info["progress"] if key else 0
        self.chunk_map.update_state(progress, info["connections"] if key else 0,
                                    info["is_complete"] if key else False, info["bitfield"] if key else "")
        if stats:
            status = "Seeding" if getattr(stats, "seeding", False) else stats.status.capitalize()
            self.overview_main.setText(f"{status}  ·  {stats.completed_human} of {stats.total_human}")
            self.overview_caption.setText(stats.error_message or str(self._selected_path()))
            self.connection_note.setText(
                f"{stats.num_peers} peers  ·  {stats.num_seeders} seeders"
                if getattr(stats, "is_torrent", False) else f"{stats.connections} connections"
            )
        elif group:
            self.overview_main.setText(f"{group.completed_parts} of {group.total_parts} archive parts")
            self.overview_caption.setText(group.status_message)
            self.connection_note.setText("Archive progress")
        else:
            self.overview_main.setText("Select a transfer to inspect it.")
            self.overview_caption.clear()
            self.connection_note.setText("Select a transfer to see its connections.")
        self.performance_note.setText(info["stats_text"] if key else "Average —  ·  Peak —")
        latency = self.global_stats.get("latency_ms")
        cap = int(self.global_stats.get("limit_bps", 0))
        profile_details = [self.global_stats.get("balance_status", "")]
        if isinstance(latency, (float, int)):
            profile_details.append(f"{latency:.0f} ms latency")
        if cap:
            profile_details.append(f"{DownloadStats._humanize_speed(cap)} limit")
        self.connection_status.setText("  ·  ".join(filter(None, profile_details)))
        files = tuple((getattr(stats, "file_names", None) or stats.files) if stats else
                      ([part.filename for part in group.parts] if group else ()))
        if files != self._files_key:
            self._files_key = files
            self.file_list.clear()
            self.file_list.addItems(files or ("No file information",))
        self.file_select.setVisible(bool(stats and getattr(stats, "is_torrent", False) and stats.files))
        activity = list(self.global_stats.get("activity", [])[-30:])
        if getattr(self, "_activity_key", None) != activity:
            self._activity_key = activity
            self.activity_list.clear()
            self.activity_list.addItems(activity or ["No recent activity"])

    def _on_stats_updated(self, stats, global_stats, groups):
        self.groups = groups
        self.global_stats = global_stats
        self.queue.source_urls = global_stats.get("source_urls", {})
        summary, _ = self.queue.process_poll_update(stats, global_stats, groups)
        for key, button in self._nav_buttons.items():
            button.set_count(summary.category_counts.get(key, 0))
        self._refresh_tree()
        selected, group = self._selected_transfer()
        if selected:
            sample = selected.download_speed
        elif group:
            sample = sum(self.queue.latest_stats[part.gid].download_speed
                         for part in group.parts if part.gid in self.queue.latest_stats)
        else:
            sample = summary.dl_bps
        self.sparkline.push_sample(sample)
        self.lbl_global_speed.setText(f"▼ {summary.dl_speed_str}   ▲ {summary.ul_speed_str}")
        self.lbl_active_tasks.setText(f"Active Tasks: {summary.active_tasks}")
        self.sleep_preventer.sync_with_download_count(summary.active_tasks)
        for completed in summary.newly_completed:
            send_notification("Download Complete", completed.name, APP_NAME, tray_icon=self.tray)

    def _on_backend_ready(self, rpc_port, browser_online):
        self._engine_port = rpc_port
        self._browser_online = browser_online
        self.engine_status.setText(f"Connected · 127.0.0.1:{rpc_port}" if rpc_port else "Reconnecting engine")
        self.engine_status.setProperty("ready", bool(rpc_port))
        self.engine_status.style().unpolish(self.engine_status)
        self.engine_status.style().polish(self.engine_status)
        self.btn_interceptor.setText("● Browser Catcher :6801" if browser_online else "○ Catcher Offline")
        self.btn_interceptor.setProperty("online", "true" if browser_online else "false")
        self.btn_interceptor.style().polish(self.btn_interceptor)
        if rpc_port and self._pending_uris:
            pending, self._pending_uris = self._pending_uris, []
            self._submit_external(pending)

    def _on_backend_error(self, message):
        self._show_notice(message)

    def _on_backend_notice(self, title, message):
        self._show_notice(f"{title} · {message}" if message else title)

    def _show_notice(self, message, *, review_link=False):
        self.notice_text.setText(str(message))
        self.notice_action.setVisible(review_link)
        self.notice_bar.reveal(True)

    def _on_clipboard_link_detected(self, text):
        self._clipboard_url = text
        self._show_notice("Download link copied to the clipboard", review_link=True)

    def _review_clipboard(self):
        self.notice_bar.reveal(False)
        self._on_add_download_dialog(self._clipboard_url)

    def accept_external_uris(self, uris):
        self._activate()
        accepted = []
        for uri in uris:
            uri = str(uri).strip()
            if uri.lower().startswith("file:"):
                local = QUrl(uri)
                if local.host() or not local.path().lower().endswith(".torrent"):
                    continue
                uri = local.toLocalFile()
            if any(c in uri for c in "\r\n\0"):
                continue
            if uri and uri not in accepted:
                accepted.append(uri)
        if not accepted:
            return
        if self._engine_port:
            self._submit_external(accepted)
        else:
            self._pending_uris.extend(uri for uri in accepted if uri not in self._pending_uris)

    def _submit_external(self, uris):
        self.backend.submit("add", "\n".join(uris), self.last_download_dir, False, True, False)

    @staticmethod
    def _dropped_sources(mime):
        values = [url.toLocalFile() or url.toString() for url in mime.urls()] if mime.hasUrls() else mime.text().splitlines()
        sources = []
        for value in values:
            value = value.strip()
            try:
                DownloadType.detect(value)
            except ValueError:
                continue
            sources.append(value)
        return sources

    def dragEnterEvent(self, event):
        if self._dropped_sources(event.mimeData()):
            event.acceptProposedAction()

    def dropEvent(self, event):
        sources = self._dropped_sources(event.mimeData())
        if sources:
            event.acceptProposedAction()
            QTimer.singleShot(0, lambda: self._on_add_download_dialog("\n".join(sources)))

    def _on_backend_finished(self):
        if self._closing:
            self.close()
        else:
            self.engine_status.setText("Engine offline")
            self.engine_status.setProperty("ready", False)
            self.engine_status.style().unpolish(self.engine_status)
            self.engine_status.style().polish(self.engine_status)

    def _finish_shutdown(self):
        self.clipboard_monitor.stop()
        self.sleep_preventer.stop()
        if self.backend.isRunning():
            if not self._stop_requested:
                self.backend.stop()
            self.backend.wait()

    def showEvent(self, event):
        super().showEvent(event)
        if not event.spontaneous() and not self._closing:
            self.setWindowOpacity(.85)
            self._window_fade.play(.85, 1., 110)

    def closeEvent(self, event):
        self._closing = True
        self.clipboard_monitor.stop()
        self.sleep_preventer.stop()
        self.tray_menu.hide()
        self.tray.hide()
        if self.backend.isRunning():
            event.ignore()
            if not self._stop_requested:
                self._stop_requested = True
                self.engine_status.setText("Shutting down…")
                self.centralWidget().setEnabled(False)
                self.menuBar().setEnabled(False)
                self.backend.stop()
                self._window_fade.play(self.windowOpacity(), .15, 90)
            return
        event.accept()


class HyDownloadApplication(QApplication):
    """Buffer macOS file-open events that arrive while the first window is starting."""
    open_uri_requested = pyqtSignal(str)

    def __init__(self, args):
        self._file_open_queue: list[str] = []
        self._file_open_ready = False
        super().__init__(args)

    def event(self, event):
        if event.type() == QEvent.Type.FileOpen:
            url = event.url()
            target = url.toLocalFile() or url.toString() or event.file()
            if target:
                if self._file_open_ready:
                    self.open_uri_requested.emit(target)
                else:
                    self._file_open_queue.append(target)
                return True
        return super().event(event)

    def take_pending_uris(self):
        pending, self._file_open_queue = self._file_open_queue, []
        return pending

    def enable_file_open_events(self):
        self._file_open_ready = True
        return self.take_pending_uris()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    app = HyDownloadApplication(sys.argv)
    app.setApplicationName(TITLE)
    app.setApplicationVersion(APP_VERSION)
    app.setStyle(get_app_style())
    _, mono_family = configure_fonts(app)
    stylesheet = get_resource_path("styles.qss")
    if stylesheet.is_file():
        app.setStyleSheet(stylesheet.read_text(encoding="utf-8"))

    uris = [arg for arg in sys.argv[1:] if arg.lower().startswith("magnet:") or arg.lower().endswith(".torrent")]
    uris = [uri if uri.lower().startswith("magnet:") else str(Path(uri).expanduser().resolve()) for uri in uris]
    try:
        protect_legacy_files()
        single_instance = SingleInstance(STATE_DIR)
        if not single_instance.start_owner():
            app.processEvents()
            uris.extend(app.take_pending_uris())
            if single_instance.forward(list(dict.fromkeys(uris))):
                return 0
            logger.error("The running HyDownload window did not acknowledge activation.")
            return 1
    except OSError as exc:
        logger.error("Could not initialize the HyDownload window: %s", exc)
        return 1

    import sqlite3
    try:
        window = MainWindow(mono_family)
    except (sqlite3.DatabaseError, OSError,RuntimeError) as exc:
        single_instance.close()
        QMessageBox.critical(None,TITLE,
            f"Could not open the local profile ({type(exc).__name__}). Check permissions and available space in {STATE_DIR}. Preserve your database before restoring a backup.")
        return 1
    app.aboutToQuit.connect(single_instance.close)
    single_instance.open_requested.connect(window.accept_external_uris)
    app.open_uri_requested.connect(lambda uri: window.accept_external_uris([uri]))
    window.show()
    uris.extend(app.enable_file_open_events())
    if uris:
        window.accept_external_uris(uris)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
