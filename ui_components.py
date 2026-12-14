"""
ui_components.py — Custom Workstation Widgets, Delegates, Icons & Dialogs
=========================================================================
Self-contained, cross-platform PyQt6 components using pure QPainter & QSS.
No OS-specific window hacks; runs identically on macOS and Windows.
"""

from __future__ import annotations

from collections import deque
from pathlib import Path
from typing import Optional

from PyQt6.QtCore import (
    QModelIndex,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QColor,
    QDragEnterEvent,
    QDropEvent,
    QFont,
    QFontDatabase,
    QFontMetrics,
    QIcon,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from download_controller import DownloadStats, DownloadType
from platform_service import (
    get_resource_path,
    get_reveal_label,
    get_sleep_label,
    register_magnet_handler,
    reveal_in_file_manager,
)
from repack_manager import RepackManager

# ── Exact 5-Color Palette Constants ──────────────────────────────────────
COLOR_CANVAS       = "#08090A"
COLOR_SURFACE      = "#121415"
COLOR_SURFACE_ALT  = "#181A1B"
COLOR_BORDER       = "#242728"
COLOR_GRID         = "#1C1F20"
COLOR_SIDEBAR      = "#798478"
COLOR_SIDEBAR_DARK = "#5E675D"
COLOR_TEXT         = "#EDF7F6"
COLOR_MUTED        = "#9CA3AF"
COLOR_BLUE         = "#2660A4"
COLOR_VERDIGRIS    = "#1B998B"
COLOR_ERROR        = "#D9534F"
COLOR_WARN         = "#D29922"

# ── Custom Tree Item Roles ───────────────────────────────────────────────
ROLE_KIND          = Qt.ItemDataRole.UserRole + 1   # "download" | "repack_group" | "repack_part"
ROLE_ID            = Qt.ItemDataRole.UserRole + 2   # gid or group_id
ROLE_PROTOCOL      = Qt.ItemDataRole.UserRole + 3   # "TORRENT" | "HTTP 16x" | "ARCHIVE" | ""
ROLE_PROGRESS      = Qt.ItemDataRole.UserRole + 4   # float 0..100
ROLE_IS_COMPLETE   = Qt.ItemDataRole.UserRole + 5   # bool
ROLE_ETA_BADGE     = Qt.ItemDataRole.UserRole + 6   # str or "" (e.g. "Verifying SHA-256")
ROLE_STATUS_RAW    = Qt.ItemDataRole.UserRole + 7   # str ("active", "paused", "error", ...)


# ════════════════════════════════════════════════════════════════════════
#  Cross-Platform Typography Configuration
# ════════════════════════════════════════════════════════════════════════

def _pick_font_family(candidates: list[str], fallback: str) -> str:
    available = set(QFontDatabase.families())
    for name in candidates:
        if name in available:
            return name
    return fallback


def configure_fonts(app: QApplication) -> tuple[str, str]:
    """
    Configure explicit QFontDatabase fallback chains so metrics never
    clip or shift between macOS and Windows.
    Returns (ui_font_family, mono_font_family).
    """
    ui_family = _pick_font_family(
        ["SF Pro Display", "Segoe UI", "Inter", "Helvetica Neue", "Arial"],
        app.font().family(),
    )
    mono_family = _pick_font_family(
        ["SF Mono", "JetBrains Mono", "Consolas", "Menlo", "Courier New"],
        "monospace",
    )
    ui_font = QFont(ui_family, 13)
    ui_font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
    app.setFont(ui_font)
    return ui_family, mono_family


def make_mono_font(mono_family: str, size: int = 12, bold: bool = False) -> QFont:
    f = QFont(mono_family, size)
    f.setStyleHint(QFont.StyleHint.Monospace)
    f.setFixedPitch(True)
    if bold:
        f.setWeight(QFont.Weight.DemiBold)
    return f


# ════════════════════════════════════════════════════════════════════════
#  Crisp Vector Icon Factory (Cross-Platform QPainter)
# ════════════════════════════════════════════════════════════════════════

def make_vector_icon(kind: str, color: str = COLOR_TEXT, size: int = 16) -> QIcon:
    """Draw crisp 1.5px stroke outline icons identically on macOS & Windows."""
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    pen = QPen(QColor(color), 1.5)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)

    s = float(size)
    m = s * 0.18

    if kind == "play":
        path = QPainterPath()
        path.moveTo(s * 0.28, s * 0.20)
        path.lineTo(s * 0.78, s * 0.50)
        path.lineTo(s * 0.28, s * 0.80)
        path.closeSubpath()
        p.drawPath(path)

    elif kind == "pause":
        p.drawLine(QPointF(s * 0.34, s * 0.22), QPointF(s * 0.34, s * 0.78))
        p.drawLine(QPointF(s * 0.66, s * 0.22), QPointF(s * 0.66, s * 0.78))

    elif kind == "trash":
        p.drawLine(QPointF(s * 0.20, s * 0.28), QPointF(s * 0.80, s * 0.28))
        p.drawLine(QPointF(s * 0.38, s * 0.18), QPointF(s * 0.62, s * 0.18))
        p.drawRoundedRect(QRectF(s * 0.26, s * 0.28, s * 0.48, s * 0.54), 1.5, 1.5)
        p.drawLine(QPointF(s * 0.42, s * 0.42), QPointF(s * 0.42, s * 0.68))
        p.drawLine(QPointF(s * 0.58, s * 0.42), QPointF(s * 0.58, s * 0.68))

    elif kind == "gear":
        cx, cy = s * 0.5, s * 0.5
        p.drawEllipse(QPointF(cx, cy), s * 0.14, s * 0.14)
        p.drawEllipse(QPointF(cx, cy), s * 0.32, s * 0.32)

    elif kind == "all":
        w = s * 0.26
        p.drawRoundedRect(QRectF(m, m, w, w), 1.5, 1.5)
        p.drawRoundedRect(QRectF(s - m - w, m, w, w), 1.5, 1.5)
        p.drawRoundedRect(QRectF(m, s - m - w, w, w), 1.5, 1.5)
        p.drawRoundedRect(QRectF(s - m - w, s - m - w, w, w), 1.5, 1.5)

    elif kind == "download":
        p.drawLine(QPointF(s * 0.5, s * 0.18), QPointF(s * 0.5, s * 0.66))
        p.drawLine(QPointF(s * 0.32, s * 0.48), QPointF(s * 0.5, s * 0.66))
        p.drawLine(QPointF(s * 0.68, s * 0.48), QPointF(s * 0.5, s * 0.66))
        p.drawLine(QPointF(s * 0.22, s * 0.80), QPointF(s * 0.78, s * 0.80))

    elif kind == "upload":
        p.drawLine(QPointF(s * 0.5, s * 0.78), QPointF(s * 0.5, s * 0.26))
        p.drawLine(QPointF(s * 0.32, s * 0.44), QPointF(s * 0.5, s * 0.26))
        p.drawLine(QPointF(s * 0.68, s * 0.44), QPointF(s * 0.5, s * 0.26))
        p.drawLine(QPointF(s * 0.22, s * 0.82), QPointF(s * 0.78, s * 0.82))

    elif kind == "folder" or kind == "archive":
        path = QPainterPath()
        path.moveTo(m, s * 0.26)
        path.lineTo(s * 0.44, s * 0.26)
        path.lineTo(s * 0.52, s * 0.34)
        path.lineTo(s - m, s * 0.34)
        path.lineTo(s - m, s - m)
        path.lineTo(m, s - m)
        path.closeSubpath()
        p.drawPath(path)

    elif kind == "check":
        p.drawLine(QPointF(s * 0.22, s * 0.52), QPointF(s * 0.42, s * 0.72))
        p.drawLine(QPointF(s * 0.42, s * 0.72), QPointF(s * 0.78, s * 0.30))

    elif kind == "file":
        path = QPainterPath()
        path.moveTo(s * 0.24, s * 0.16)
        path.lineTo(s * 0.60, s * 0.16)
        path.lineTo(s * 0.76, s * 0.32)
        path.lineTo(s * 0.76, s * 0.84)
        path.lineTo(s * 0.24, s * 0.84)
        path.closeSubpath()
        p.drawPath(path)

    elif kind == "torrent":
        p.drawEllipse(QPointF(s * 0.5, s * 0.5), s * 0.32, s * 0.32)
        p.drawLine(QPointF(s * 0.5, s * 0.30), QPointF(s * 0.5, s * 0.68))
        p.drawLine(QPointF(s * 0.36, s * 0.54), QPointF(s * 0.5, s * 0.68))
        p.drawLine(QPointF(s * 0.64, s * 0.54), QPointF(s * 0.5, s * 0.68))

    elif kind == "chevron_up":
        p.drawLine(QPointF(s * 0.24, s * 0.62), QPointF(s * 0.5, s * 0.36))
        p.drawLine(QPointF(s * 0.5, s * 0.36), QPointF(s * 0.76, s * 0.62))

    elif kind == "chevron_down":
        p.drawLine(QPointF(s * 0.24, s * 0.38), QPointF(s * 0.5, s * 0.64))
        p.drawLine(QPointF(s * 0.5, s * 0.64), QPointF(s * 0.76, s * 0.38))

    elif kind == "terminal":
        p.drawRoundedRect(QRectF(m, s * 0.22, s - 2 * m, s * 0.56), 2.0, 2.0)
        p.drawLine(QPointF(s * 0.30, s * 0.42), QPointF(s * 0.42, s * 0.52))
        p.drawLine(QPointF(s * 0.42, s * 0.52), QPointF(s * 0.30, s * 0.62))
        p.drawLine(QPointF(s * 0.48, s * 0.62), QPointF(s * 0.66, s * 0.62))

    p.end()
    return QIcon(pm)


# ════════════════════════════════════════════════════════════════════════
#  Sidebar Category Pill Button
# ════════════════════════════════════════════════════════════════════════

class SidebarNavButton(QFrame):
    """Clickable category row inside the Grey Olive (#798478) sidebar."""

    clicked = pyqtSignal(str)

    def __init__(self, key: str, label: str, icon_kind: str, parent=None):
        super().__init__(parent)
        self.key = key
        self.setObjectName("SidebarCategoryBtn")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumHeight(34)

        row = QHBoxLayout(self)
        row.setContentsMargins(10, 4, 10, 4)
        row.setSpacing(8)

        self.icon_lbl = QLabel()
        self.icon_lbl.setPixmap(make_vector_icon(icon_kind, COLOR_TEXT, 15).pixmap(15, 15))
        self.icon_lbl.setFixedSize(16, 16)
        self.icon_lbl.setStyleSheet("background: transparent;")
        row.addWidget(self.icon_lbl)

        self.text_lbl = QLabel(label)
        self.text_lbl.setObjectName("SidebarCategoryLabel")
        row.addWidget(self.text_lbl, stretch=1)

        self.badge_lbl = QLabel("0")
        self.badge_lbl.setObjectName("SidebarCountBadge")
        self.badge_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.badge_lbl.setMinimumWidth(22)
        row.addWidget(self.badge_lbl)

        self.set_active(False)

    def set_count(self, count: int):
        self.badge_lbl.setText(str(count))

    def set_active(self, active: bool):
        val = "true" if active else "false"
        self.setProperty("active", val)
        self.badge_lbl.setProperty("active", val)
        self.style().unpolish(self)
        self.style().polish(self)
        self.style().unpolish(self.badge_lbl)
        self.style().polish(self.badge_lbl)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.key)
        super().mousePressEvent(event)


# ════════════════════════════════════════════════════════════════════════
#  Custom Transfer Queue Delegate (46px rows, tags, badges, progress bars)
# ════════════════════════════════════════════════════════════════════════

class TransferItemDelegate(QStyledItemDelegate):
    """
    Renders high-contrast workstation rows for the QTreeWidget:
      Col 0 (Name):     Icon + Filename + Protocol Pill (TORRENT / HTTP 16x / ARCHIVE)
      Col 1 (Size):     Tabular monospace size
      Col 2 (Speed):    Tabular monospace speed
      Col 3 (ETA):      Inline badge (e.g. Verifying SHA-256), Complete (#1B998B), or ETA
      Col 4 (Progress): Rounded bar (#2660A4 / #1B998B) + percentage, or Complete
    """

    def __init__(self, mono_family: str, parent=None):
        super().__init__(parent)
        self.mono_family = mono_family
        self._icons = {
            "TORRENT": make_vector_icon("torrent", COLOR_TEXT, 16),
            "HTTP 16x": make_vector_icon("file", COLOR_TEXT, 16),
            "ARCHIVE": make_vector_icon("folder", COLOR_TEXT, 16),
            "PART": make_vector_icon("file", COLOR_MUTED, 15),
        }

    def sizeHint(self, option, index: QModelIndex) -> QSize:
        sz = super().sizeHint(option, index)
        return QSize(sz.width(), 46)

    def paint(self, painter: QPainter, option, index: QModelIndex):
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # Let Qt draw base selection/hover background first
        self.initStyleOption(option, index)
        style = option.widget.style() if option.widget else QApplication.style()
        option_bg = option
        option_bg.text = ""
        option_bg.icon = QIcon()
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, option_bg, painter, option.widget)

        col = index.column()
        rect: QRect = option.rect
        kind = index.data(ROLE_KIND) or "download"
        proto = index.data(ROLE_PROTOCOL) or ""
        text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")

        if col == 0:
            self._paint_name_col(painter, option, rect, text, kind, proto)
        elif col in (1, 2):
            self._paint_mono_col(painter, rect, text, COLOR_TEXT)
        elif col == 3:
            self._paint_eta_col(painter, option, rect, index, text)
        elif col == 4:
            self._paint_progress_col(painter, option, rect, index, kind, proto)

        painter.restore()

    def _paint_name_col(self, painter: QPainter, option, rect: QRect, text: str, kind: str, proto: str):
        x = rect.left() + 8
        cy = rect.center().y()

        # Icon
        icon_key = "PART" if kind == "repack_part" else (proto if proto in self._icons else "HTTP 16x")
        icon = self._icons[icon_key]
        icon_sz = 16
        icon.paint(painter, QRect(x, cy - icon_sz // 2, icon_sz, icon_sz))
        x += icon_sz + 8

        # Protocol badge measurements
        badge_w = 0
        badge_pad = 8
        if proto:
            badge_font = QFont(option.font)
            badge_font.setPointSize(10)
            badge_font.setWeight(QFont.Weight.Bold)
            fm_b = QFontMetrics(badge_font)
            badge_w = fm_b.horizontalAdvance(proto) + 14 + badge_pad

        avail_w = max(40, rect.right() - x - badge_w - 8)
        name_font = QFont(option.font)
        name_font.setWeight(QFont.Weight.Medium if kind != "repack_part" else QFont.Weight.Normal)
        painter.setFont(name_font)
        fm = QFontMetrics(name_font)
        elided = fm.elidedText(text, Qt.TextElideMode.ElideMiddle, avail_w)

        painter.setPen(QColor(COLOR_TEXT))
        text_w = fm.horizontalAdvance(elided)
        painter.drawText(QRect(x, rect.top(), avail_w, rect.height()),
                         Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, elided)

        if proto:
            bx = x + min(text_w, avail_w) + 8
            by = cy - 10
            bw = badge_w - badge_pad
            bh = 20
            bg_color = COLOR_VERDIGRIS if proto == "ARCHIVE" else COLOR_BLUE
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(bg_color))
            painter.drawRoundedRect(QRectF(bx, by, bw, bh), 4.0, 4.0)

            badge_font = QFont(option.font)
            badge_font.setPointSize(10)
            badge_font.setWeight(QFont.Weight.Bold)
            painter.setFont(badge_font)
            painter.setPen(QColor(COLOR_TEXT))
            painter.drawText(QRect(bx, by, bw, bh), Qt.AlignmentFlag.AlignCenter, proto)

    def _paint_mono_col(self, painter: QPainter, rect: QRect, text: str, color: str):
        painter.setFont(make_mono_font(self.mono_family, 12))
        painter.setPen(QColor(color))
        painter.drawText(rect.adjusted(8, 0, -8, 0),
                         Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)

    def _paint_eta_col(self, painter: QPainter, option, rect: QRect, index: QModelIndex, text: str):
        badge = index.data(ROLE_ETA_BADGE) or ""
        is_complete = bool(index.data(ROLE_IS_COMPLETE))
        raw_status = str(index.data(ROLE_STATUS_RAW) or "").lower()

        if badge:
            b_font = QFont(option.font)
            b_font.setPointSize(11)
            b_font.setWeight(QFont.Weight.Medium)
            fm = QFontMetrics(b_font)
            bw = min(rect.width() - 12, fm.horizontalAdvance(badge) + 16)
            bh = 22
            bx = rect.left() + 6
            by = rect.center().y() - bh // 2

            bg = COLOR_ERROR if raw_status == "error" else "#202325"
            border = COLOR_ERROR if raw_status == "error" else "#34393B"
            painter.setPen(QPen(QColor(border), 1.0))
            painter.setBrush(QColor(bg))
            painter.drawRoundedRect(QRectF(bx, by, bw, bh), 5.0, 5.0)
            painter.setFont(b_font)
            painter.setPen(QColor(COLOR_TEXT))
            painter.drawText(QRect(bx, by, bw, bh), Qt.AlignmentFlag.AlignCenter,
                             fm.elidedText(badge, Qt.TextElideMode.ElideRight, bw - 8))
        elif is_complete:
            painter.setFont(QFont(option.font))
            painter.setPen(QColor(COLOR_VERDIGRIS))
            painter.drawText(rect.adjusted(8, 0, -8, 0),
                             Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, "Complete")
        else:
            self._paint_mono_col(painter, rect, text, COLOR_TEXT)

    def _paint_progress_col(self, painter: QPainter, option, rect: QRect, index: QModelIndex, kind: str, proto: str):
        is_complete = bool(index.data(ROLE_IS_COMPLETE))
        pct = float(index.data(ROLE_PROGRESS) or 0.0)
        pct = max(0.0, min(100.0, pct))

        # Child archive parts that are finished show crisp Verdigris "Complete" text like the mockup
        if kind == "repack_part" and is_complete:
            painter.setFont(QFont(option.font))
            painter.setPen(QColor(COLOR_VERDIGRIS))
            painter.drawText(rect.adjusted(8, 0, -8, 0),
                             Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, "Complete")
            return

        if kind == "repack_part" and not is_complete and pct <= 0.0:
            return

        # Bar + right-aligned percentage
        pct_w = 46
        bar_x = rect.left() + 8
        bar_w = max(30, rect.width() - pct_w - 20)
        bar_h = 6
        bar_y = rect.center().y() - bar_h // 2

        # Track
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(COLOR_BORDER))
        painter.drawRoundedRect(QRectF(bar_x, bar_y, bar_w, bar_h), 3.0, 3.0)

        # Fill
        if pct > 0.0:
            fill_w = max(6.0, bar_w * (pct / 100.0))
            use_verdigris = is_complete or proto == "ARCHIVE" or pct >= 70.0
            fill_color = COLOR_VERDIGRIS if use_verdigris else COLOR_BLUE
            painter.setBrush(QColor(fill_color))
            painter.drawRoundedRect(QRectF(bar_x, bar_y, fill_w, bar_h), 3.0, 3.0)

        # Percentage label
        painter.setFont(make_mono_font(self.mono_family, 11))
        painter.setPen(QColor(COLOR_TEXT))
        pct_rect = QRect(bar_x + bar_w + 8, rect.top(), pct_w, rect.height())
        painter.drawText(pct_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                         f"{int(round(pct))}%")


# ════════════════════════════════════════════════════════════════════════
#  Throughput Telemetry Sparkline (QPainter)
# ════════════════════════════════════════════════════════════════════════

class SparklineWidget(QWidget):
    """Real-time speed sparkline drawn with a crisp #2660A4 stroke over #1C1F20 grid."""

    def __init__(self, max_points: int = 60, parent=None):
        super().__init__(parent)
        self._samples: deque[float] = deque([0.0] * max_points, maxlen=max_points)
        self.setMinimumHeight(86)

    def push_sample(self, bytes_per_sec: float):
        self._samples.append(max(0.0, float(bytes_per_sec)))
        self.update()

    def clear_samples(self):
        for i in range(len(self._samples)):
            self._samples[i] = 0.0
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        r = self.rect().adjusted(1, 1, -1, -1)
        # Subtle grid background
        p.setPen(QPen(QColor(COLOR_GRID), 1.0))
        rows = 4
        cols = 12
        for i in range(1, rows):
            y = r.top() + (r.height() * i) / rows
            p.drawLine(QPointF(r.left(), y), QPointF(r.right(), y))
        for j in range(1, cols):
            x = r.left() + (r.width() * j) / cols
            p.drawLine(QPointF(x, r.top()), QPointF(x, r.bottom()))

        p.drawRoundedRect(QRectF(r), 4.0, 4.0)

        pts = list(self._samples)
        if not pts:
            return

        peak = max(max(pts), 1024.0)  # minimum 1 KB/s scale so flatline sits cleanly at bottom
        n = len(pts)
        step_x = r.width() / max(1, n - 1)

        line_path = QPainterPath()
        fill_path = QPainterPath()

        for idx, val in enumerate(pts):
            x = r.left() + idx * step_x
            norm = min(1.0, val / (peak * 1.15))
            y = r.bottom() - 4 - norm * (r.height() - 10)
            if idx == 0:
                line_path.moveTo(x, y)
                fill_path.moveTo(x, r.bottom())
                fill_path.lineTo(x, y)
            else:
                line_path.lineTo(x, y)
                fill_path.lineTo(x, y)

        fill_path.lineTo(r.right(), r.bottom())
        fill_path.closeSubpath()

        # Subtle solid-alpha fill (no neon glow)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(38, 96, 164, 38))
        p.drawPath(fill_path)

        # Crisp #2660A4 Baltic Blue line
        pen = QPen(QColor(COLOR_BLUE), 2.0)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(line_path)


# ════════════════════════════════════════════════════════════════════════
#  16-Segment Connection Chunk Map Visualizer
# ════════════════════════════════════════════════════════════════════════

class ChunkMapWidget(QWidget):
    """
    16-segment horizontal block visualizer:
      - Uses aria2's real piece bitfield hex string when available.
      - Falls back to a segmented progress indicator when bitfield is absent.
    """

    SEGMENTS = 16

    def __init__(self, parent=None):
        super().__init__(parent)
        self._progress: float = 0.0
        self._active_conns: int = 0
        self._is_complete: bool = False
        self._bitfield: str = ""
        self._segment_states: list[int] = [0] * self.SEGMENTS  # 0=empty, 1=partial/active, 2=complete
        self.setMinimumHeight(42)

    @property
    def has_real_bitfield(self) -> bool:
        return bool(self._bitfield)

    def update_state(self, progress: float, active_conns: int, is_complete: bool, bitfield: str = ""):
        self._progress = max(0.0, min(100.0, progress))
        self._active_conns = max(0, active_conns)
        self._is_complete = is_complete
        self._bitfield = (bitfield or "").strip()
        self._segment_states = self._compute_segments()
        self.update()

    def _compute_segments(self) -> list[int]:
        if self._is_complete:
            return [2] * self.SEGMENTS

        if self._bitfield:
            try:
                bits = "".join(f"{int(ch, 16):04b}" for ch in self._bitfield)
                if bits:
                    states: list[int] = []
                    n = len(bits)
                    for i in range(self.SEGMENTS):
                        start = (i * n) // self.SEGMENTS
                        end = max(start + 1, ((i + 1) * n) // self.SEGMENTS)
                        slice_bits = bits[start:end]
                        ones = slice_bits.count("1")
                        if ones == len(slice_bits):
                            states.append(2)
                        elif ones > 0:
                            states.append(1)
                        else:
                            states.append(0)
                    return states
            except ValueError:
                pass

        # Fallback segmented progress bar when aria2 bitfield is not yet available
        completed_blocks = int((self._progress / 100.0) * self.SEGMENTS)
        active_blocks = 1 if (self._active_conns > 0 and completed_blocks < self.SEGMENTS) else 0
        out: list[int] = []
        for i in range(self.SEGMENTS):
            if i < completed_blocks:
                out.append(2)
            elif i < completed_blocks + active_blocks:
                out.append(1)
            else:
                out.append(0)
        return out

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        r = self.rect()
        gap = 5
        total_gaps = (self.SEGMENTS - 1) * gap
        block_w = max(8.0, (r.width() - total_gaps) / self.SEGMENTS)
        block_h = min(32.0, float(r.height() - 4))
        y = r.top() + (r.height() - block_h) / 2.0

        p.setPen(Qt.PenStyle.NoPen)
        for i, state in enumerate(self._segment_states):
            x = r.left() + i * (block_w + gap)
            if state == 2:
                color = COLOR_VERDIGRIS
            elif state == 1:
                color = COLOR_BLUE
            else:
                color = COLOR_BORDER
            p.setBrush(QColor(color))
            p.drawRoundedRect(QRectF(x, y, block_w, block_h), 4.0, 4.0)


# ════════════════════════════════════════════════════════════════════════
#  Add Download Modal (Batch URLs, Magnets, .torrent Drag-and-Drop, Repacks)
# ════════════════════════════════════════════════════════════════════════

class AddDownloadDialog(QDialog):
    """
    Unified modal supporting:
      - Single or batch HTTP/HTTPS URLs (one per line)
      - Magnet links
      - .torrent file drag-and-drop or browse
      - Automatic multi-part split archive detection (.part01.rar, .001, etc.)
      - Output folder selection (persisted by MainWindow)
    """

    def __init__(
        self,
        parent=None,
        default_dir: Path | str = Path.home() / "Downloads",
        initial_text: str = "",
        repack_mgr: Optional[RepackManager] = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Add URL / Magnet / Batch")
        self.setMinimumWidth(620)
        self.setAcceptDrops(True)
        self._repack_mgr = repack_mgr

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        lbl_hint = QLabel("Paste one or more HTTP/HTTPS URLs, magnet links, or drop a .torrent file below:")
        lbl_hint.setStyleSheet(f"color: {COLOR_MUTED}; font-size: 12px;")
        layout.addWidget(lbl_hint)

        self.input_edit = QTextEdit()
        self.input_edit.setPlaceholderText(
            "https://example.com/archive.zip\n"
            "magnet:?xt=urn:btih:...\n"
            "Or paste multi-part archive links (.part01.rar ... .part30.rar)"
        )
        self.input_edit.setMinimumHeight(110)
        self.input_edit.setMaximumHeight(160)
        if initial_text:
            self.input_edit.setPlainText(initial_text)
        layout.addWidget(self.input_edit)

        # Browse torrent + detection badge row
        row_src = QHBoxLayout()
        self.lbl_detected = QLabel("Enter URLs, magnet URI, or drop a .torrent file")
        self.lbl_detected.setStyleSheet(f"color: {COLOR_MUTED}; font-size: 12px;")
        row_src.addWidget(self.lbl_detected, stretch=1)

        btn_torrent = QPushButton("Browse .torrent…")
        btn_torrent.clicked.connect(self._browse_torrent)
        row_src.addWidget(btn_torrent)
        layout.addLayout(row_src)

        # Output directory
        row_dir = QHBoxLayout()
        lbl_dir = QLabel("Save To:")
        lbl_dir.setFixedWidth(64)
        row_dir.addWidget(lbl_dir)

        self.dir_field = QLineEdit(str(default_dir))
        row_dir.addWidget(self.dir_field, stretch=1)

        btn_dir = QPushButton("Choose…")
        btn_dir.clicked.connect(self._browse_dir)
        row_dir.addWidget(btn_dir)
        layout.addLayout(row_dir)

        # Archive batch options (shown when multi-part links are detected)
        self.grp_archive = QGroupBox("Split Archive Batch Options")
        arch_row = QHBoxLayout(self.grp_archive)
        self.chk_sequential = QCheckBox("Sequential Queue (1 part at a time)")
        self.chk_sequential.setChecked(True)
        arch_row.addWidget(self.chk_sequential)

        self.chk_auto_verify = QCheckBox("Verify Checksums (SHA-256 / MD5)")
        self.chk_auto_verify.setChecked(True)
        arch_row.addWidget(self.chk_auto_verify)

        self.chk_auto_extract = QCheckBox("Auto-Extract (7z)")
        self.chk_auto_extract.setChecked(True)
        arch_row.addWidget(self.chk_auto_extract)
        self.grp_archive.setVisible(False)
        layout.addWidget(self.grp_archive)

        # Action buttons
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        btn_cancel = QPushButton("Cancel")
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(btn_cancel)

        self.btn_add = QPushButton("Start Download")
        self.btn_add.setObjectName("DialogPrimaryBtn")
        self.btn_add.clicked.connect(self.accept)
        btn_row.addWidget(self.btn_add)
        layout.addLayout(btn_row)

        self.input_edit.textChanged.connect(self._on_text_changed)
        if initial_text:
            self._on_text_changed()

    # ── Drag & Drop for .torrent files ───────────────────────────────────

    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls() or event.mimeData().hasText():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent):
        if event.mimeData().hasUrls():
            lines = [u.toLocalFile() or u.toString() for u in event.mimeData().urls()]
            existing = self.input_edit.toPlainText().strip()
            combined = "\n".join([existing] + lines) if existing else "\n".join(lines)
            self.input_edit.setPlainText(combined.strip())
        elif event.mimeData().hasText():
            self.input_edit.setPlainText(event.mimeData().text().strip())

    def _browse_torrent(self):
        p, _ = QFileDialog.getOpenFileName(self, "Open Torrent File", "", "Torrent Files (*.torrent);;All (*)")
        if p:
            self.input_edit.setPlainText(p)

    def _browse_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Select Download Directory", self.dir_field.text())
        if d:
            self.dir_field.setText(d)

    def is_multipart_batch(self) -> bool:
        lines = [l.strip() for l in self.input_edit.toPlainText().splitlines() if l.strip()]
        if len(lines) < 2 or not self._repack_mgr:
            return False
        clusters = self._repack_mgr.parse_links_blob(self.input_edit.toPlainText())
        return any(len(items) >= 2 for items in clusters.values())

    def _on_text_changed(self):
        raw = self.input_edit.toPlainText().strip()
        lines = [l.strip() for l in raw.splitlines() if l.strip()]
        if not lines:
            self.lbl_detected.setText("Enter URLs, magnet URI, or drop a .torrent file")
            self.lbl_detected.setStyleSheet(f"color: {COLOR_MUTED}; font-size: 12px;")
            self.grp_archive.setVisible(False)
            return

        if self.is_multipart_batch():
            clusters = self._repack_mgr.parse_links_blob(raw)
            total_parts = sum(len(v) for v in clusters.values())
            self.lbl_detected.setText(f"Archive Batch Detected: {len(clusters)} group(s), {total_parts} parts")
            self.lbl_detected.setStyleSheet(f"color: {COLOR_VERDIGRIS}; font-weight: 600; font-size: 12px;")
            self.grp_archive.setVisible(True)
            return

        self.grp_archive.setVisible(False)
        if len(lines) == 1:
            try:
                dt = DownloadType.detect(lines[0])
                labels = {
                    DownloadType.HTTP: "Direct HTTP/HTTPS Link (16x Multi-Chunk)",
                    DownloadType.MAGNET: "BitTorrent Magnet Link",
                    DownloadType.TORRENT: "Local BitTorrent File",
                }
                self.lbl_detected.setText(labels.get(dt, str(dt)))
                self.lbl_detected.setStyleSheet(f"color: {COLOR_VERDIGRIS}; font-weight: 600; font-size: 12px;")
            except ValueError:
                self.lbl_detected.setText("Unrecognized URL or file path")
                self.lbl_detected.setStyleSheet(f"color: {COLOR_MUTED}; font-size: 12px;")
        else:
            self.lbl_detected.setText(f"Batch Queue: {len(lines)} transfer(s)")
            self.lbl_detected.setStyleSheet(f"color: {COLOR_BLUE}; font-weight: 600; font-size: 12px;")


# ════════════════════════════════════════════════════════════════════════
#  Settings & Browser Extension Modal
# ════════════════════════════════════════════════════════════════════════

class SettingsDialog(QDialog):
    """Application settings, sleep guard, clipboard monitor, and browser extension guide."""

    def __init__(
        self,
        parent=None,
        download_dir: Path | str = "",
        clipboard_enabled: bool = True,
        sleep_enabled: bool = True,
        pairing_token: str = "",
    ):
        super().__init__(parent)
        self.setWindowTitle("Settings & Browser Integration")
        self.setMinimumWidth(580)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        grp_gen = QGroupBox("General & Power Management")
        form = QFormLayout(grp_gen)
        form.setSpacing(10)

        row_dir = QHBoxLayout()
        self.dir_field = QLineEdit(str(download_dir))
        row_dir.addWidget(self.dir_field, stretch=1)
        btn_dir = QPushButton("Choose…")
        btn_dir.clicked.connect(self._browse_dir)
        row_dir.addWidget(btn_dir)
        form.addRow("Default Folder:", row_dir)

        self.chk_clipboard = QCheckBox("Monitor clipboard for magnet links & archive URLs")
        self.chk_clipboard.setChecked(clipboard_enabled)
        form.addRow("Clipboard:", self.chk_clipboard)

        self.chk_sleep = QCheckBox(get_sleep_label())
        self.chk_sleep.setChecked(sleep_enabled)
        form.addRow("Sleep Guard:", self.chk_sleep)

        row_mag = QHBoxLayout()
        btn_magnet = QPushButton("Set as Default for Magnet & .torrent")
        btn_magnet.clicked.connect(self._on_register_magnet)
        row_mag.addWidget(btn_magnet)
        self.lbl_magnet_status = QLabel("")
        self.lbl_magnet_status.setStyleSheet(f"color: {COLOR_VERDIGRIS}; font-size: 11px;")
        row_mag.addWidget(self.lbl_magnet_status, stretch=1)
        form.addRow("Magnet Links:", row_mag)

        layout.addWidget(grp_gen)

        grp_ext = QGroupBox("Browser Companion Extension (Chrome / Edge / Brave / Arc)")
        vbox_ext = QVBoxLayout(grp_ext)
        ext_folder = get_resource_path("extension")
        lbl_guide = QLabel(
            "1. Open <code>chrome://extensions</code> (or <code>edge://extensions</code>).<br>"
            "2. Enable <b>Developer mode</b> in the top-right.<br>"
            "3. Click <b>Load unpacked</b> and select:<br>"
            f"<code>{ext_folder}</code>"
        )
        lbl_guide.setWordWrap(True)
        lbl_guide.setStyleSheet(f"color: {COLOR_TEXT}; font-size: 12px;")
        vbox_ext.addWidget(lbl_guide)

        btn_copy = QPushButton("Copy Extension Folder Path")
        btn_copy.clicked.connect(lambda: QApplication.clipboard().setText(str(ext_folder)))
        vbox_ext.addWidget(btn_copy)

        row_tok = QHBoxLayout()
        tok_field = QLineEdit(pairing_token)
        tok_field.setReadOnly(True)
        tok_field.setEchoMode(QLineEdit.EchoMode.Password)
        row_tok.addWidget(tok_field, stretch=1)
        btn_copy_tok = QPushButton("Copy Pairing Token")
        btn_copy_tok.clicked.connect(lambda: QApplication.clipboard().setText(pairing_token))
        row_tok.addWidget(btn_copy_tok)
        vbox_ext.addLayout(row_tok)

        layout.addWidget(grp_ext)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)

    def _browse_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Select Default Download Folder", self.dir_field.text())
        if d:
            self.dir_field.setText(d)

    def _on_register_magnet(self):
        ok, msg = register_magnet_handler()
        self.lbl_magnet_status.setStyleSheet(
            f"color: {COLOR_VERDIGRIS if ok else COLOR_ERROR}; font-size: 11px;"
        )
        self.lbl_magnet_status.setText("Registered ✓" if ok else "Failed")
        from PyQt6.QtWidgets import QMessageBox
        if ok:
            QMessageBox.information(self, "Magnet Handler", msg)
        else:
            QMessageBox.warning(self, "Magnet Handler", msg)


# ════════════════════════════════════════════════════════════════════════
#  Download Details Inspector Modal
# ════════════════════════════════════════════════════════════════════════

class DownloadDetailsDialog(QDialog):
    """Detailed inspector for a download's statistics and file properties."""

    def __init__(self, parent: QWidget, stats: DownloadStats, default_dir: Path):
        super().__init__(parent)
        self.setWindowTitle(f"Transfer Details — {stats.name}")
        self.setMinimumWidth(540)
        layout = QVBoxLayout(self)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        form.setSpacing(8)

        lbl_name = QLabel(stats.name)
        lbl_name.setWordWrap(True)
        lbl_name.setStyleSheet("font-weight: 600; font-size: 13px;")
        form.addRow("File Name:", lbl_name)

        status_color = COLOR_VERDIGRIS if stats.is_complete else (COLOR_ERROR if stats.is_error else COLOR_BLUE)
        lbl_status = QLabel(stats.status.capitalize())
        lbl_status.setStyleSheet(f"font-weight: 600; color: {status_color}; font-size: 13px;")
        form.addRow("Status:", lbl_status)

        size_str = (
            f"{stats.completed_human} / {stats.total_human} ({stats.progress:.1f}%)"
            if stats.total_bytes > 0 else "Fetching metadata..."
        )
        form.addRow("File Size:", QLabel(size_str))

        dur_str = stats.duration_human if stats.duration_human != "—" else "In progress..."
        form.addRow("Time Taken:", QLabel(dur_str))
        form.addRow("Average Speed:", QLabel(stats.avg_speed_human if stats.avg_speed > 0 else "—"))
        form.addRow("Peak Speed:", QLabel(stats.max_speed_human if stats.max_speed > 0 else "—"))
        form.addRow("Current Speed:", QLabel(stats.download_speed_human if not stats.is_complete else "—"))

        peer_info = (
            f"{stats.num_peers} peers, {stats.num_seeders} seeders"
            if (stats.num_peers > 0 or stats.num_seeders > 0)
            else f"{stats.connections} active connection(s)"
        )
        form.addRow("Swarm / Conns:", QLabel(peer_info))

        dest_path = stats.files[0] if stats.files else str(default_dir)
        lbl_path = QLabel(dest_path)
        lbl_path.setWordWrap(True)
        lbl_path.setStyleSheet(f"color: {COLOR_MUTED}; font-size: 11px;")
        form.addRow("Destination:", lbl_path)

        layout.addLayout(form)

        btn_box = QHBoxLayout()
        btn_reveal = QPushButton(get_reveal_label())
        btn_reveal.clicked.connect(lambda: reveal_in_file_manager(dest_path))
        btn_box.addWidget(btn_reveal)
        btn_box.addStretch()

        btn_close = QPushButton("Close")
        btn_close.setObjectName("DialogPrimaryBtn")
        btn_close.clicked.connect(self.accept)
        btn_box.addWidget(btn_close)

        layout.addSpacing(8)
        layout.addLayout(btn_box)
